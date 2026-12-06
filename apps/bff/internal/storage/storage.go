package storage

import (
	"context"
	"errors"
	"io"
	"time"
)

var ErrObjectNotExist = errors.New("object does not exist")
var ErrGenerationMismatch = errors.New("object generation mismatch")
var ErrGenerationManaged = errors.New("generated output is managed by the pipeline")
var ErrGenerationStateUnavailable = errors.New("generation state unavailable")
var ErrDeclaredObjectUnavailable = errors.New("declared generation object unavailable")
var ErrLeaseCleanup = errors.New("lease cleanup failed")
var ErrQueryGenerationUnpinned = errors.New("query generation is not pinned")
var ErrQueryGenerationIdentityUnavailable = errors.New("query generation identity unavailable")
var ErrReadLimitExceeded = errors.New("file exceeds bounded read limit")

// ReadBoundedBody reads at most maxBytes+1 bytes from the actual stream so an
// unknown-size body cannot be accepted after a truncated maxBytes read.
func ReadBoundedBody(reader io.Reader, maxBytes int64) ([]byte, error) {
	if maxBytes < 0 || maxBytes == int64(^uint64(0)>>1) {
		return nil, errors.New("invalid bounded read limit")
	}
	data, err := io.ReadAll(io.LimitReader(reader, maxBytes+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > maxBytes {
		return nil, ErrReadLimitExceeded
	}
	return data, nil
}

// ReadExactBoundedBody uses a size already obtained from trusted object
// attributes to allocate one exact body buffer, then verifies both short and
// long streams. This avoids io.ReadAll's geometric buffer growth for large
// immutable objects while retaining a max+1 integrity check.
func ReadExactBoundedBody(reader io.Reader, expectedBytes, maxBytes int64) ([]byte, error) {
	if expectedBytes < 0 || maxBytes < 0 || expectedBytes > maxBytes || expectedBytes > int64(int(^uint(0)>>1)) {
		return nil, errors.New("invalid exact bounded read size")
	}
	data := make([]byte, int(expectedBytes))
	if expectedBytes > 0 {
		if _, err := io.ReadFull(reader, data); err != nil {
			return nil, err
		}
	}
	var sentinel [1]byte
	n, err := reader.Read(sentinel[:])
	if n > 0 {
		return nil, ErrReadLimitExceeded
	}
	if err == nil {
		// Retry once through ReadFull when a Reader reports (0, nil), so this
		// path distinguishes an empty stream from a stalled reader.
		n, err = io.ReadFull(reader, sentinel[:])
		if n > 0 {
			return nil, ErrReadLimitExceeded
		}
	}
	if err != nil && !errors.Is(err, io.EOF) {
		return nil, err
	}
	return data, nil
}

// BoundedFileReader reads at most maxBytes+1 bytes and reports
// ErrReadLimitExceeded when the object is larger. It is an optional Store
// capability so callers can enforce tighter limits without changing the
// general ReadFile contract.
type BoundedFileReader interface {
	ReadFileBounded(context.Context, string, int64) ([]byte, error)
}

// QueryGenerationIdentity is the privacy-safe identity of a pinned concept
// corpus. An empty ConceptsDigest is reserved for explicit local legacy mode.
type QueryGenerationIdentity struct {
	ProjectID      string
	GenerationID   string
	ConceptsDigest string
}

// QueryGenerationIdentityProvider exposes the identity of an already pinned
// storage view without permitting a fresh manifest or object read.
type QueryGenerationIdentityProvider interface {
	QueryGenerationIdentity(context.Context) (QueryGenerationIdentity, error)
}

// RetryGenerationCleanup performs bounded, exact-generation cleanup with a
// fresh background timeout for every attempt. Cleanup must remain possible
// after a request or worker context is cancelled, but provider errors never
// cross this shared seam.
func RetryGenerationCleanup(generation int64, timeout time.Duration, attempts int, remove func(context.Context, int64) error) error {
	if generation <= 0 || timeout <= 0 || attempts <= 0 || remove == nil {
		return ErrLeaseCleanup
	}
	for attempt := 0; attempt < attempts; attempt++ {
		ctx, cancel := context.WithTimeout(context.Background(), timeout)
		err := remove(ctx, generation)
		cancel()
		if err == nil {
			return nil
		}
	}
	return ErrLeaseCleanup
}

// WikiPage represents a wiki source or concept page.
type WikiPage struct {
	Slug              string   `json:"slug"`
	Title             string   `json:"title"`
	ID                string   `json:"id"`
	Path              string   `json:"path"`
	Sources           []string `json:"sources,omitempty"`
	Status            string   `json:"status"`
	UpdatedAt         *string  `json:"updated_at"`
	AddedAt           *string  `json:"added_at,omitempty"`
	ContentUpdatedAt  *string  `json:"content_updated_at" extensions:"x-nullable"`
	Quality           string   `json:"quality,omitempty"`
	Concepts          []string `json:"concepts,omitempty"`
	SourceURL         string   `json:"source_url,omitempty"`
	RawSource         string   `json:"raw_source,omitempty"`
	RawPath           string   `json:"raw_path,omitempty"`
	AnnotationAllowed bool     `json:"annotation_allowed"`
	HasAnnotation     bool     `json:"has_annotation"`
	AnnotationDirty   bool     `json:"annotation_dirty"`
	RawDirty          bool     `json:"raw_dirty"`
	Dirty             bool     `json:"dirty"`
	LifecycleStatus   string   `json:"lifecycle_status,omitempty"`
	AnnUpdatedAt      string   `json:"ann_updated_at,omitempty"`
}

// Project represents a user project discovered in wiki storage.
type Project struct {
	ID        string `json:"id"`
	CreatedAt string `json:"created_at"`
}

// MarkdownFile is a direct markdown object under a project directory.
type MarkdownFile struct {
	Slug string
	Path string
	Data []byte
}

// RawFile is a file under a project's raw/ directory; Name is relative to raw/.
type RawFile struct {
	Name    string
	Path    string
	Size    int64
	Updated time.Time
	Created time.Time
	SHA256  string
}

// ObjectMeta is the inexpensive metadata needed for cache objects.
type ObjectMeta struct {
	Path          string
	Generation    int64
	Updated       time.Time
	SHA256        string
	RawPath       string
	HasAnnotation bool
}

// ConditionalWriter is deliberately small so handlers do not depend on a
// concrete storage implementation.
type ConditionalWriter interface {
	ReadFileWithGeneration(context.Context, string) ([]byte, int64, error)
	WriteFileIfGeneration(context.Context, []byte, string, int64) (int64, error)
}

// ObjectDeleter removes one object only when its recorded generation still
// matches. It is intentionally separate from Store so cleanup callers cannot
// broaden ordinary read/write capabilities.
type ObjectDeleter interface {
	DeleteFile(context.Context, string, int64) error
}

// ObjectLister exposes metadata-only prefix listing.
type ObjectLister interface {
	ListObjectMeta(context.Context, string) ([]ObjectMeta, error)
}

// GenerationAware reports whether a project has committed immutable output.
// It is intentionally optional so local filesystem development remains legacy.
type GenerationAware interface {
	HasCurrentManifest(context.Context) (bool, error)
}

// GenerationRebuilder performs a complete derived-artifact rebuild into a
// new immutable generation and advances the current pointer with CAS.
type GenerationRebuilder interface {
	RebuildIndexGeneration(context.Context, GenerationRebuildPlanner) (GenerationRebuildResult, error)
}

type GenerationRebuildPlanner func(context.Context, string) (GenerationRebuildPlan, error)

type GenerationRebuildPlan struct {
	ConceptCount   int
	SourceCount    int
	MigratedOldIDs int
	RedirectCount  int
}

type GenerationRebuildResult struct {
	Status          string `json:"status"`
	OldGeneration   string `json:"old_generation"`
	NewGeneration   string `json:"new_generation"`
	ConceptCount    int    `json:"concept_count"`
	SourceCount     int    `json:"source_count"`
	MigratedOldIDs  int    `json:"migrated_old_id_count"`
	RedirectCount   int    `json:"redirect_count"`
	AnnotationCount int    `json:"annotation_count"`
}

// LegacyGenerationWriteSession is a narrow migration capability. It is used
// only while rebuilding a pre-manifest project so generated paths cannot race
// the worker's manifest commit.
type LegacyGenerationWriteSession interface {
	BeginLegacyGenerationWrite(context.Context) (Store, func(context.Context) error, error)
}

// ViewPinner captures the immutable generated-output view for one operation.
// Implementations return a Store whose generated reads cannot observe a later
// manifest commit. Local filesystem stores intentionally return themselves.
type ViewPinner interface {
	Pin(context.Context) (Store, error)
}

// ViewToken identifies a pinned immutable view without exposing paths or
// tenant identity. It is used only for process-local cache partitioning.
type ViewToken interface {
	ViewToken() string
}

// Store is the project-scoped wiki storage contract used by BFF read/write paths.
type Store interface {
	Prefix() string
	ReadFile(ctx context.Context, relPath string) ([]byte, error)
	WriteBytes(ctx context.Context, data []byte, relPath string) (string, error)
	WriteBytesAtomic(ctx context.Context, data []byte, tmpPath, finalPath string) (string, error)
	ListProjects(ctx context.Context, userID string) ([]Project, error)
	ListConcepts(ctx context.Context, includeDrafts bool) ([]WikiPage, error)
	ListSources(ctx context.Context) ([]WikiPage, error)
	ListConceptsFromCache(ctx context.Context) ([]WikiPage, error)
	ListSourcesFromCache(ctx context.Context) ([]WikiPage, error)
	GetPage(ctx context.Context, slug, category string) (*WikiPage, []byte, error)
	ListMarkdownFiles(ctx context.Context, dir string) ([]MarkdownFile, error)
	ListRawFiles(ctx context.Context) ([]RawFile, error)
	BucketStats(ctx context.Context) (int64, int64, error)
	GetMetaSHA256(ctx context.Context, relPath string) (string, error)
}

// RootStore can derive project-scoped stores from request identity.
type RootStore interface {
	Store
	Scope(userID, projectID string) Store
}
