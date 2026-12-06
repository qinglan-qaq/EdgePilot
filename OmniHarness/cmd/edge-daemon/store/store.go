// Package store is the edge daemon's durable sync WAL and metadata store.
//
// It implements spec §7.2.4 with bbolt: five buckets (meta, events, files,
// acks, conflicts) hold pending change events, the local file index, sync
// metadata, applied ACK records, and conflict records. The public API does
// not expose bbolt; callers only use Open, Append, Pending, GetFile, MarkAck,
// Snapshot, and the small meta/conflict seams.
//
// Consistency boundary: Append writes the pending event and updates the
// file's current SHA-256 in one bbolt transaction; MarkAck removes the pending
// event, updates files.last_synced_sha256, and records the ACK in one
// transaction. Snapshot reads all buckets in one read transaction, so it never
// observes a half-applied ACK.
package store

import (
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	bolt "go.etcd.io/bbolt"
)

// Bucket names from spec §7.2.4. bucketBlocked persists path-keyed tombstone
// blocks: paths whose local state could not be applied (read or inbound write
// failure) and therefore must never be reconciled into a cloud DELETE.
const (
	bucketMeta      = "meta"
	bucketEvents    = "events"
	bucketFiles     = "files"
	bucketAcks      = "acks"
	bucketConflicts = "conflicts"
	bucketBlocked   = "blocked"
)

// openTimeout bounds how long Open waits for the bbolt file lock. A second
// process opening the same database fails instead of blocking indefinitely.
const openTimeout = time.Second

// Meta bucket keys from spec §7.2.4.
const (
	metaLocalRevision      = "local_revision"
	metaWorkspaceID        = "workspace_id"
	metaLastServerRevision = "last_server_revision"
	metaNeedsFullReconcile = "needs_full_reconcile"
)

// Sentinel errors returned by the store.
var (
	// ErrEmptyPath is returned by Open when the database path is empty.
	ErrEmptyPath = errors.New("store: empty database path")
	// ErrEmptyEventID is returned by Append when the event has no idempotency key.
	ErrEmptyEventID = errors.New("store: empty event id")
	// ErrUnknownEvent is returned by MarkAck when neither a pending event nor a
	// retained ACK exists for the event_id.
	ErrUnknownEvent = errors.New("store: unknown event id")
	// ErrEmptyBlockedPath is returned when a blocked tombstone has no path.
	ErrEmptyBlockedPath = errors.New("store: empty blocked path")
)

// Event is one pending local change. EventID is the global idempotency key.
type Event struct {
	EventID string `json:"event_id"`
	Path    string `json:"path"`
	Op      string `json:"op"`
	SHA256  string `json:"sha256"`
}

// FileState is the cached state of one workspace path.
//
// UpdatedAt is refreshed when Append changes the current SHA-256. Size and
// Mode are reserved for callers that can observe them; the public Append API
// only carries a hash, so they stay zero when the store creates an entry.
type FileState struct {
	SHA256           string    `json:"sha256"`
	LastSyncedSHA256 string    `json:"last_synced_sha256"`
	AckRevision      uint64    `json:"ack_revision"`
	Size             int64     `json:"size"`
	Mode             uint32    `json:"mode"`
	UpdatedAt        time.Time `json:"updated_at"`
}

// Meta is the sync metadata kept in the meta bucket.
type Meta struct {
	WorkspaceID        string `json:"workspace_id,omitempty"`
	LocalRevision      uint64 `json:"local_revision"`
	LastServerRevision uint64 `json:"last_server_revision"`
	NeedsFullReconcile bool   `json:"needs_full_reconcile"`
}

// Conflict is one durable conflict record keyed by event_id. It mirrors the
// CONFLICT payload from proto/sync_protocol.json.
type Conflict struct {
	EventID           string `json:"event_id"`
	Path              string `json:"path"`
	LocalSHA256       string `json:"local_sha256"`
	RemoteSHA256      string `json:"remote_sha256"`
	BaseSHA256        string `json:"base_sha256"`
	LocalConflictPath string `json:"local_conflict_path"`
}

// StoreSnapshot is a consistent point-in-time view of the persistent state.
type StoreSnapshot struct {
	Pending   []Event              `json:"pending"`
	Files     map[string]FileState `json:"files"`
	Meta      Meta                 `json:"meta"`
	Conflicts []Conflict           `json:"conflicts"`
}

// ackRecord is the acks bucket value from spec §7.2.4.
type ackRecord struct {
	Revision  uint64    `json:"revision"`
	AppliedAt time.Time `json:"applied_at"`
}

// blockedRecord is the blocked bucket value. Paths are the bucket keys; the
// value only records when the block was raised so operators can age them.
type blockedRecord struct {
	BlockedAt time.Time `json:"blocked_at"`
}

// Store is a bbolt-backed sync WAL.
type Store struct {
	db *bolt.DB
}

// Open opens or creates the database at path.
//
// The parent directory is created with 0700 and the database file with 0600.
// Callers (not the store) are responsible for keeping path outside --local-dir.
func Open(path string) (*Store, error) {
	if strings.TrimSpace(path) == "" {
		return nil, ErrEmptyPath
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return nil, err
	}
	db, err := bolt.Open(path, 0o600, &bolt.Options{Timeout: openTimeout})
	if err != nil {
		return nil, err
	}
	err = db.Update(func(tx *bolt.Tx) error {
		for _, name := range []string{bucketMeta, bucketEvents, bucketFiles, bucketAcks, bucketConflicts, bucketBlocked} {
			if _, err := tx.CreateBucketIfNotExists([]byte(name)); err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		_ = db.Close()
		return nil, err
	}
	return &Store{db: db}, nil
}

// Close closes the underlying database. It must not race with other calls.
func (s *Store) Close() error {
	return s.db.Close()
}

// Append durably enqueues e and refreshes the path's current SHA-256 in the
// same transaction. Re-appending an event_id that is already pending or was
// already acknowledged is a no-op, which makes transport retries idempotent.
func (s *Store) Append(e Event) error {
	if e.EventID == "" {
		return ErrEmptyEventID
	}
	return s.db.Update(func(tx *bolt.Tx) error {
		acks := tx.Bucket([]byte(bucketAcks))
		if acks.Get([]byte(e.EventID)) != nil {
			return nil // already applied; keep the ACK record authoritative
		}
		events := tx.Bucket([]byte(bucketEvents))
		if _, _, found, err := findPendingEvent(events, e.EventID); err != nil {
			return err
		} else if found {
			return nil
		}

		raw, err := json.Marshal(e)
		if err != nil {
			return err
		}
		seq, err := events.NextSequence()
		if err != nil {
			return err
		}
		if err := events.Put(binary.BigEndian.AppendUint64(nil, seq), raw); err != nil {
			return err
		}

		if e.Path == "" {
			return nil
		}
		files := tx.Bucket([]byte(bucketFiles))
		state, _, err := readFileState(files, e.Path)
		if err != nil {
			return err
		}
		state.SHA256 = e.SHA256
		state.UpdatedAt = time.Now().UTC()
		return writeFileState(files, e.Path, state)
	})
}

// Pending returns all unacknowledged events in append order.
func (s *Store) Pending() ([]Event, error) {
	out := make([]Event, 0)
	err := s.db.View(func(tx *bolt.Tx) error {
		return tx.Bucket([]byte(bucketEvents)).ForEach(func(_, v []byte) error {
			var e Event
			if err := json.Unmarshal(v, &e); err != nil {
				return err
			}
			out = append(out, e)
			return nil
		})
	})
	return out, err
}

// GetFile returns the cached state for path. The boolean is false when path
// has never been observed.
func (s *Store) GetFile(path string) (FileState, bool, error) {
	var state FileState
	found := false
	err := s.db.View(func(tx *bolt.Tx) error {
		var err error
		state, found, err = readFileState(tx.Bucket([]byte(bucketFiles)), path)
		return err
	})
	return state, found, err
}

// MarkAck applies a SYNC_ACK. It removes the pending event, sets
// files.last_synced_sha256 to sha, records the ACK by event_id, and advances
// meta.local_revision to the ACK revision. All of that happens in one
// transaction.
//
// MarkAck deliberately does not touch files.sha256: the current local hash is
// owned by watcher writes (spec §7.2.6), so ACKing an older event must not
// regress a hash already updated by a newer pending event.
//
// An event_id with a retained ACK is a no-op so replayed ACKs are idempotent.
// An event_id with neither a pending event nor an ACK returns ErrUnknownEvent.
func (s *Store) MarkAck(eventID string, revision uint64, sha string) error {
	if eventID == "" {
		return ErrUnknownEvent
	}
	return s.db.Update(func(tx *bolt.Tx) error {
		events := tx.Bucket([]byte(bucketEvents))
		seq, event, found, err := findPendingEvent(events, eventID)
		if err != nil {
			return err
		}
		acks := tx.Bucket([]byte(bucketAcks))
		if !found {
			if acks.Get([]byte(eventID)) != nil {
				return nil
			}
			return fmt.Errorf("%w: %s", ErrUnknownEvent, eventID)
		}
		if err := events.Delete(seq); err != nil {
			return err
		}
		if event.Path != "" {
			files := tx.Bucket([]byte(bucketFiles))
			state, _, err := readFileState(files, event.Path)
			if err != nil {
				return err
			}
			// A replayed older ACK must not regress the trusted base.  Revision
			// 0 is the explicit clear path (it is never an applied data ACK).
			if revision == 0 || revision >= state.AckRevision {
				state.LastSyncedSHA256 = sha
				if revision > state.AckRevision {
					state.AckRevision = revision
				}
			}
			if err := writeFileState(files, event.Path, state); err != nil {
				return err
			}
		}
		ack, err := json.Marshal(ackRecord{Revision: revision, AppliedAt: time.Now().UTC()})
		if err != nil {
			return err
		}
		if err := acks.Put([]byte(eventID), ack); err != nil {
			return err
		}
		meta, err := getMetaTx(tx)
		if err != nil {
			return err
		}
		if revision > meta.LocalRevision {
			meta.LocalRevision = revision
			return putMetaTx(tx, meta)
		}
		return nil
	})
}

// DropEvent removes a pending event without recording an ACK and without
// touching the file's trusted last_synced_sha256. It is used when a permanent
// cloud rejection must force a reconcile instead of pretending the event was
// applied.
func (s *Store) DropEvent(eventID string) error {
	if eventID == "" {
		return ErrUnknownEvent
	}
	return s.db.Update(func(tx *bolt.Tx) error {
		events := tx.Bucket([]byte(bucketEvents))
		seq, _, found, err := findPendingEvent(events, eventID)
		if err != nil {
			return err
		}
		if !found {
			return ErrUnknownEvent
		}
		return events.Delete(seq)
	})
}

// PutBlocked durably marks path as blocked. While a path is blocked it must not
// be reconciled into a cloud DELETE: its local state is unknown because a read
// or an inbound write failed. Repeated calls are idempotent.
func (s *Store) PutBlocked(path string) error {
	if strings.TrimSpace(path) == "" {
		return ErrEmptyBlockedPath
	}
	raw, err := json.Marshal(blockedRecord{BlockedAt: time.Now().UTC()})
	if err != nil {
		return err
	}
	return s.db.Update(func(tx *bolt.Tx) error {
		return tx.Bucket([]byte(bucketBlocked)).Put([]byte(path), raw)
	})
}

// ClearBlocked removes the block for path. Clearing a path that is not blocked
// is a no-op. It is called after a successful inbound write restores the
// path's local and cloud state to a known agreement.
func (s *Store) ClearBlocked(path string) error {
	if strings.TrimSpace(path) == "" {
		return ErrEmptyBlockedPath
	}
	return s.db.Update(func(tx *bolt.Tx) error {
		return tx.Bucket([]byte(bucketBlocked)).Delete([]byte(path))
	})
}

// BlockedTombstones returns the set of blocked paths. The returned map is a
// copy and safe to retain after the call.
func (s *Store) BlockedTombstones() (map[string]bool, error) {
	out := make(map[string]bool)
	err := s.db.View(func(tx *bolt.Tx) error {
		return tx.Bucket([]byte(bucketBlocked)).ForEach(func(k, _ []byte) error {
			out[string(k)] = true
			return nil
		})
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

// PutMeta replaces the sync metadata in one transaction.
func (s *Store) PutMeta(m Meta) error {
	return s.db.Update(func(tx *bolt.Tx) error {
		return putMetaTx(tx, m)
	})
}

// GetMeta returns the sync metadata. Missing keys read as zero values.
func (s *Store) GetMeta() (Meta, error) {
	var m Meta
	err := s.db.View(func(tx *bolt.Tx) error {
		var err error
		m, err = getMetaTx(tx)
		return err
	})
	return m, err
}

// PutConflict stores a conflict record keyed by its event_id, replacing any
// existing record with the same event_id.
func (s *Store) PutConflict(c Conflict) error {
	if c.EventID == "" {
		return ErrEmptyEventID
	}
	raw, err := json.Marshal(c)
	if err != nil {
		return err
	}
	return s.db.Update(func(tx *bolt.Tx) error {
		return tx.Bucket([]byte(bucketConflicts)).Put([]byte(c.EventID), raw)
	})
}

// Conflicts returns all durable conflict records ordered by event_id.
func (s *Store) Conflicts() ([]Conflict, error) {
	out := make([]Conflict, 0)
	err := s.db.View(func(tx *bolt.Tx) error {
		return tx.Bucket([]byte(bucketConflicts)).ForEach(func(_, v []byte) error {
			var c Conflict
			if err := json.Unmarshal(v, &c); err != nil {
				return err
			}
			out = append(out, c)
			return nil
		})
	})
	return out, err
}

// Snapshot returns pending events, the file index, metadata, and conflicts
// from a single read transaction. The returned maps and slices are copies and
// safe to retain after the snapshot returns.
func (s *Store) Snapshot() (StoreSnapshot, error) {
	snap := StoreSnapshot{
		Pending:   make([]Event, 0),
		Files:     make(map[string]FileState),
		Conflicts: make([]Conflict, 0),
	}
	err := s.db.View(func(tx *bolt.Tx) error {
		if err := tx.Bucket([]byte(bucketEvents)).ForEach(func(_, v []byte) error {
			var e Event
			if err := json.Unmarshal(v, &e); err != nil {
				return err
			}
			snap.Pending = append(snap.Pending, e)
			return nil
		}); err != nil {
			return err
		}
		if err := tx.Bucket([]byte(bucketFiles)).ForEach(func(k, v []byte) error {
			var state FileState
			if err := json.Unmarshal(v, &state); err != nil {
				return err
			}
			snap.Files[string(k)] = state
			return nil
		}); err != nil {
			return err
		}
		if err := tx.Bucket([]byte(bucketConflicts)).ForEach(func(_, v []byte) error {
			var c Conflict
			if err := json.Unmarshal(v, &c); err != nil {
				return err
			}
			snap.Conflicts = append(snap.Conflicts, c)
			return nil
		}); err != nil {
			return err
		}
		meta, err := getMetaTx(tx)
		if err != nil {
			return err
		}
		snap.Meta = meta
		return nil
	})
	return snap, err
}

// findPendingEvent scans the events bucket for eventID and returns its sequence
// key and decoded value. Events are keyed by sequence (not event_id), so this
// is a linear scan; the pending queue is bounded by one sync window in practice.
func findPendingEvent(events *bolt.Bucket, eventID string) ([]byte, Event, bool, error) {
	var seq []byte
	var event Event
	found := false
	err := events.ForEach(func(k, v []byte) error {
		if found {
			return nil
		}
		var e Event
		if err := json.Unmarshal(v, &e); err != nil {
			return err
		}
		if e.EventID == eventID {
			seq = append([]byte(nil), k...)
			event = e
			found = true
		}
		return nil
	})
	return seq, event, found, err
}

func readFileState(files *bolt.Bucket, path string) (FileState, bool, error) {
	raw := files.Get([]byte(path))
	if raw == nil {
		return FileState{}, false, nil
	}
	var state FileState
	if err := json.Unmarshal(raw, &state); err != nil {
		return FileState{}, false, err
	}
	return state, true, nil
}

func writeFileState(files *bolt.Bucket, path string, state FileState) error {
	raw, err := json.Marshal(state)
	if err != nil {
		return err
	}
	return files.Put([]byte(path), raw)
}

func getMetaTx(tx *bolt.Tx) (Meta, error) {
	var m Meta
	b := tx.Bucket([]byte(bucketMeta))
	if raw := b.Get([]byte(metaLocalRevision)); raw != nil {
		v, err := strconv.ParseUint(string(raw), 10, 64)
		if err != nil {
			return Meta{}, err
		}
		m.LocalRevision = v
	}
	if raw := b.Get([]byte(metaLastServerRevision)); raw != nil {
		v, err := strconv.ParseUint(string(raw), 10, 64)
		if err != nil {
			return Meta{}, err
		}
		m.LastServerRevision = v
	}
	if raw := b.Get([]byte(metaWorkspaceID)); raw != nil {
		m.WorkspaceID = string(raw)
	}
	if raw := b.Get([]byte(metaNeedsFullReconcile)); raw != nil {
		v, err := strconv.ParseBool(string(raw))
		if err != nil {
			return Meta{}, err
		}
		m.NeedsFullReconcile = v
	}
	return m, nil
}

func putMetaTx(tx *bolt.Tx, m Meta) error {
	b := tx.Bucket([]byte(bucketMeta))
	values := map[string]string{
		metaWorkspaceID:        m.WorkspaceID,
		metaLocalRevision:      strconv.FormatUint(m.LocalRevision, 10),
		metaLastServerRevision: strconv.FormatUint(m.LastServerRevision, 10),
		metaNeedsFullReconcile: strconv.FormatBool(m.NeedsFullReconcile),
	}
	for k, v := range values {
		if err := b.Put([]byte(k), []byte(v)); err != nil {
			return err
		}
	}
	return nil
}
