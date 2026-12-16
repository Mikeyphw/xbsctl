package eventbridge

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
)

const historyMaxRecords = 64
const historyMaxBytes = 96_000

// History shares the HMAC-covered atomic envelope with the current observation.
// Floor is the highest discarded publication sequence. Heartbeats need not be contiguous.
type History struct {
	Epoch   string          `json:"epoch"`
	Floor   int             `json:"floor"`
	Records []HistoryRecord `json:"records"`
}
type HistoryRecord struct {
	Sequence  int            `json:"sequence"`
	IssuedAt  int64          `json:"issued_at"`
	NewChange bool           `json:"new_change"`
	Event     map[string]any `json:"event"`
	Status    map[string]any `json:"status"`
}

func compactRecord(sequence int, event, status map[string]any) HistoryRecord {
	e, s := map[string]any{}, map[string]any{}
	for _, k := range []string{"safe_mode", "last_change", "active", "inactive", "profiles"} {
		if v, ok := event[k]; ok {
			e[k] = v
		}
	}
	for _, k := range []string{"mode", "active_events", "active_profiles", "daemon_running", "config_sha256", "disk_config_sha256", "config_conflict"} {
		if v, ok := status[k]; ok {
			s[k] = v
		}
	}
	return HistoryRecord{Sequence: sequence, Event: e, Status: s}
}

func historyFrom(value any, sequence int) (History, error) {
	var h History
	raw := CanonicalJSON(value)
	if len(raw) > historyMaxBytes {
		return h, fmt.Errorf("history exceeds bounds")
	}
	if err := json.Unmarshal(raw, &h); err != nil {
		return h, err
	}
	if len(h.Epoch) != 32 || !isHex(h.Epoch) || h.Floor < 0 || h.Floor > sequence || h.Records == nil || len(h.Records) > historyMaxRecords {
		return h, fmt.Errorf("invalid history metadata")
	}
	last := h.Floor
	for _, r := range h.Records {
		if r.Sequence <= last || r.Sequence > sequence || r.IssuedAt <= 0 || r.Event == nil || r.Status == nil {
			return h, fmt.Errorf("invalid history sequence")
		}
		last = r.Sequence
	}
	return h, nil
}

func nextHistory(paths Paths, key []byte, sequence int, issued int64, event, status map[string]any) (History, error) {
	var h History
	var priorRecord *HistoryRecord
	previous, err := boundedRead(paths.Envelope, MaxEnvelopeBytes, true)
	if err == nil {
		verified, verifyErr := verifyData(key, previous)
		if verifyErr == nil {
			prior, _ := numberInt(verified["sequence"])
			if prior >= sequence {
				return h, fmt.Errorf("publication sequence did not advance")
			}
			if payload, ok := verified["payload"].(map[string]any); ok {
				e, _ := payload["event"].(map[string]any)
				st, _ := payload["status"].(map[string]any)
				r := compactRecord(prior, e, st)
				priorRecord = &r
			}
			if v, ok := verified["history"]; ok {
				h, err = historyFrom(v, prior)
				if err != nil {
					return h, err
				}
				if sequence > prior+1 {
					h.Records = []HistoryRecord{}
					h.Floor = sequence - 1
				}
			}
		} else {
			var b *BridgeError
			if !errors.As(verifyErr, &b) || b.Code != "key_mismatch" {
				return h, verifyErr
			}
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return h, err
	}
	if h.Epoch == "" {
		b := make([]byte, 16)
		if _, err = rand.Read(b); err != nil {
			return h, err
		}
		h = History{hex.EncodeToString(b), sequence - 1, []HistoryRecord{}}
	}
	record := compactRecord(sequence, event, status)
	if priorRecord != nil && len(h.Records) > 0 {
		old := *priorRecord
		old.Sequence = sequence
		if CompareDigest(CanonicalJSON(old), CanonicalJSON(record)) {
			return h, nil
		}
	}
	record.IssuedAt = issued
	record.NewChange = record.Event["last_change"] != nil && (priorRecord == nil || !CompareDigest(CanonicalJSON(priorRecord.Event["last_change"]), CanonicalJSON(record.Event["last_change"])))
	h.Records = append(h.Records, record)
	for len(h.Records) > historyMaxRecords || len(CanonicalJSON(h)) > historyMaxBytes {
		h.dropFirst()
	}
	return h, nil
}
func (h *History) dropFirst() {
	if len(h.Records) > 0 {
		h.Floor = h.Records[0].Sequence
		h.Records = h.Records[1:]
	}
}

// Sign generic JSON objects so verifier and publisher use identical key ordering.
func historyObject(h History) map[string]any {
	var out map[string]any
	_ = json.Unmarshal(CanonicalJSON(h), &out)
	return out
}
