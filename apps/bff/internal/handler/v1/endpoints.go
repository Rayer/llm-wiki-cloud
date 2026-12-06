package v1

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode"

	"cloud.google.com/go/firestore"
	"cloud.google.com/go/storage"
	"github.com/gin-gonic/gin"
	"github.com/rayer/llm-wiki-bff/internal/auth"
	"github.com/rayer/llm-wiki-bff/internal/authconsumer"
	"github.com/rayer/llm-wiki-bff/internal/buildinfo"
	"github.com/rayer/llm-wiki-bff/internal/config"
	scopedfirestore "github.com/rayer/llm-wiki-bff/internal/firestore"
	"github.com/rayer/llm-wiki-bff/internal/gcs"
	"github.com/rayer/llm-wiki-bff/internal/generation"
	"github.com/rayer/llm-wiki-bff/internal/handler"
	"github.com/rayer/llm-wiki-bff/internal/localcloud"
	"github.com/rayer/llm-wiki-bff/internal/observability"
	"github.com/rayer/llm-wiki-bff/internal/pipelinediagnostic"
	"github.com/rayer/llm-wiki-bff/internal/pipelinequota"
	"github.com/rayer/llm-wiki-bff/internal/profileruntime"
	"github.com/rayer/llm-wiki-bff/internal/query"
	store "github.com/rayer/llm-wiki-bff/internal/storage"
	"github.com/rayer/llm-wiki-bff/internal/suggestedqueries"
	"github.com/rayer/llm-wiki-bff/internal/wikiindex"
	"google.golang.org/api/iterator"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

const (
	defaultMetadataTokenURL = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
	defaultCloudRunJobURL   = config.DefaultPipelineJobURL
	defaultWorkerCommands   = `[["run","--auto-approve"]]`
)

var (
	errIndexNotFound                    = errors.New("index not found")
	errFirestoreNotConfigured           = errors.New("Firestore client is not configured")
	errInvalidAdminProjectRecord        = errors.New("invalid admin project record")
	errPipelineExecutionNotFound        = handler.ErrPipelineExecutionNotFound
	errWikiStorageNotConfigured         = errors.New("wiki storage is not configured")
	errAdminDeleteStorageUnsupported    = errors.New("admin delete storage capability is unavailable")
	errPipelineInvocationOutcomeUnknown = errors.New("pipeline invocation outcome is unknown")
)

const (
	pipelineLogStatePending     = "pending"
	pipelineLogStateAvailable   = "available"
	pipelineLogStateUnavailable = "unavailable"
	maxPipelineDiagnosticBytes  = 4 << 10
)

// Health handles GET /api/v1/health.
//
//	@Summary		Health check
//	@Description	Returns the V1 API health status.
//	@Tags			health
//	@Produce		json
//	@Success		200		{object}	handler.HealthResponse
//	@Security		BearerAuth
//	@Router			/api/v1/health [get]
func (h *Handler) Health(c *gin.Context) {
	c.JSON(http.StatusOK, handler.HealthResponse{Status: "ok"})
}

// Index handles GET /api/v1/index.
//
//	@Summary		Read generated index
//	@Description	Returns the cached ID map JSON for the request scope.
//	@Tags			index
//	@Produce		json
//	@Success		200	{object}	map[string]any
//	@Failure		404	{object}	handler.ErrorResponse
//	@Failure		500	{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Security		ProjectHeader
//	@Router			/api/v1/index [get]
func (h *Handler) Index(c *gin.Context) {
	gcsClient, err := h.GetGCSClient(c)
	if err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "generated data unavailable"})
		return
	}

	data, err := readIndexJSON(c.Request.Context(), gcsClient)
	if err != nil {
		if errors.Is(err, errIndexNotFound) {
			c.JSON(http.StatusNotFound, handler.ErrorResponse{Error: "index not found"})
			return
		}
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: generatedDataUnavailableMessage})
		return
	}

	c.Data(http.StatusOK, "application/json; charset=utf-8", data)
}

type indexReader interface {
	ReadFile(context.Context, string) ([]byte, error)
}

func readIndexJSON(ctx context.Context, reader indexReader) ([]byte, error) {
	data, err := reader.ReadFile(ctx, idMapPath)
	if err != nil {
		if errors.Is(err, storage.ErrObjectNotExist) {
			return nil, errIndexNotFound
		}
		return nil, fmt.Errorf("read index: %w", err)
	}
	return data, nil
}

// ListProjects handles GET /api/v1/projects.
//
//	@Summary		List user projects
//	@Description	Returns all projects for the authenticated user.
//	@Tags			projects
//	@Produce		json
//	@Success		200	{array}		handler.ProjectResponse
//	@Failure		401	{object}	handler.ErrorResponse
//	@Failure		500	{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Router			/api/v1/projects [get]
func (h *Handler) ListProjects(c *gin.Context) {
	userID := c.GetString("userID")
	if strings.TrimSpace(userID) == "" {
		observability.WriteDataJSON(c, http.StatusUnauthorized, handler.ErrorResponse{Error: "user not authenticated"})
		return
	}
	if h.firestore != nil && h.firestore.Raw() != nil {
		ctx, span := observability.StartDataPhase(c.Request.Context(), "load")
		resp, err := h.listFirestoreProjects(ctx, userID)
		if err != nil {
			observability.FinishDataSpan(span, observability.DataErrorOutcome(err))
		} else {
			observability.SetDataCount(span, "items", int64(len(resp)))
			observability.FinishDataSpan(span, "success")
		}
		if err != nil {
			observability.WriteDataJSON(c, http.StatusInternalServerError, handler.ErrorResponse{Error: "projects unavailable"})
			return
		}
		if len(resp) > 0 {
			observability.WriteDataJSON(c, http.StatusOK, resp)
			return
		}
	}
	if h.store == nil {
		observability.WriteDataJSON(c, http.StatusInternalServerError, handler.ErrorResponse{Error: "wiki storage is not configured"})
		return
	}

	ctx, span := observability.StartDataPhase(c.Request.Context(), "read")
	projects, err := h.store.ListProjects(ctx, userID)
	if err != nil {
		observability.FinishDataSpan(span, observability.DataErrorOutcome(err))
	} else {
		observability.SetDataCount(span, "items", int64(len(projects)))
		observability.FinishDataSpan(span, "success")
	}
	if err != nil {
		observability.WriteDataJSON(c, http.StatusInternalServerError, handler.ErrorResponse{Error: "projects unavailable"})
		return
	}

	resp := make([]handler.ProjectResponse, 0, len(projects))
	for _, project := range projects {
		name := project.ID
		// Try project index.md title first
		if data, err := h.store.Scope(userID, project.ID).ReadFile(c.Request.Context(), "index.md"); err == nil {
			if title := projectTitleFromIndex(data); title != "" {
				name = title
			}
		}
		// If still using project ID, try Firestore for the actual name
		if name == project.ID && h.firestore != nil && h.firestore.Raw() != nil {
			docID := userID + "_" + project.ID
			if doc, err := scopedfirestore.Collection(h.firestore.Raw(), "projects").Doc(docID).Get(c.Request.Context()); err == nil {
				if fsName, ok := doc.Data()["name"].(string); ok && strings.TrimSpace(fsName) != "" {
					name = fsName
				}
			}
		}
		resp = append(resp, handler.ProjectResponse{
			ID:          project.ID,
			Name:        name,
			CreatedAt:   project.CreatedAt,
			LastUsedAt:  h.projectLastUsedAt(c.Request.Context(), userID, project.ID),
			Description: "",
		})
	}

	observability.WriteDataJSON(c, http.StatusOK, resp)
}

// RenameProject handles PATCH /api/v1/projects/{projectID} for the owner.
//
//	@Summary		Rename an owned project
//	@Description	Updates only the display name of a project owned by the authenticated user. The JSON body is limited to 1024 bytes; name is trimmed and must be 1-64 Unicode code points.
//	@Tags			projects
//	@Accept			json
//	@Produce		json
//	@Param			projectID	path	string	true	"Project ID"
//	@Param			body		body	renameProjectRequest	true	"New project name"
//	@Success		200	{object}	renameProjectResponse
//	@Failure		400	{object}	handler.ErrorResponse
//	@Failure		401	{object}	handler.ErrorResponse
//	@Failure		404	{object}	handler.ErrorResponse
//	@Failure		413	{object}	handler.ErrorResponse
//	@Failure		500	{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Router			/api/v1/projects/{projectID} [patch]
func (h *Handler) RenameProject(c *gin.Context) {
	userID := strings.TrimSpace(c.GetString("userID"))
	if userID == "" {
		c.JSON(http.StatusUnauthorized, handler.ErrorResponse{Error: "user not authenticated"})
		return
	}
	projectID := strings.TrimSpace(c.Param("projectID"))
	if !auth.ValidPathSegment(projectID) {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "invalid project ID"})
		return
	}

	c.Request.Body = http.MaxBytesReader(c.Writer, c.Request.Body, maxRenameRequestBytes)
	var body renameProjectRequest
	if err := decodeRenameProjectJSON(c.Request.Body, &body); err != nil {
		if errors.Is(err, errRenameBodyTooLarge) {
			c.JSON(http.StatusRequestEntityTooLarge, handler.ErrorResponse{Error: "request body too large"})
			return
		}
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "invalid JSON: " + err.Error()})
		return
	}
	name, err := normalizeProjectName(body.Name)
	if err != nil {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: err.Error()})
		return
	}

	if err := h.renameOwnedProject(c.Request.Context(), userID, projectID, name); err != nil {
		switch {
		case errors.Is(err, errProjectNotFound):
			c.JSON(http.StatusNotFound, handler.ErrorResponse{Error: "project not found"})
		case errors.Is(err, errFirestoreNotConfigured):
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "Firestore client is not configured"})
		default:
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "project update unavailable"})
		}
		return
	}

	c.JSON(http.StatusOK, renameProjectResponse{ID: projectID, Name: name})
}

func (h *Handler) renameOwnedProject(ctx context.Context, userID, projectID, name string) error {
	adapter := h.projectRenameTransaction
	if adapter == nil {
		if h.firestore != nil && h.firestore.Raw() != nil {
			adapter = firestoreProjectRenameTransaction{client: h.firestore.Raw()}
		}
	}
	if adapter == nil && h.projectRename != nil {
		if err := h.projectRename(ctx, userID, projectID, name); err != nil {
			return err
		}
		logProjectRename("updated", userID, projectID)
		return nil
	}
	if adapter == nil {
		return errFirestoreNotConfigured
	}
	if err := adapter.RenameProject(ctx, userID, projectID, name, func(docID string, data map[string]interface{}) bool {
		kind, record, ok := classifyAdminProjectDocForOwner(docID, data, userID)
		return ok && kind == adminRealProjectDoc && record.projectID == projectID
	}); err != nil {
		return err
	}
	logProjectRename("updated", userID, projectID)
	return nil
}

func (h *Handler) listFirestoreProjects(ctx context.Context, userID string) ([]handler.ProjectResponse, error) {
	iter := scopedfirestore.Collection(h.firestore.Raw(), "projects").Documents(ctx)
	defer iter.Stop()

	resp := make([]handler.ProjectResponse, 0)
	for {
		doc, err := iter.Next()
		if err != nil {
			if errors.Is(err, iterator.Done) {
				break
			}
			return nil, fmt.Errorf("list projects: %w", err)
		}
		project, uid, ok := projectResponseFromFirestoreDoc(doc.Ref.ID, doc.Data())
		if !ok || uid != userID {
			continue
		}
		if _, _, err := projectDescriptionValues(doc.Data()); err != nil {
			return nil, fmt.Errorf("read project description: %w", err)
		}
		resp = append(resp, project)
	}
	return resp, nil
}

func projectResponseFromFirestoreDoc(docID string, data map[string]interface{}) (handler.ProjectResponse, string, bool) {
	if kind, record, ok := classifyAdminProjectDoc(docID, data); ok {
		if kind == adminIdempotencyMarkerDoc {
			return handler.ProjectResponse{}, "", false
		}
		return handler.ProjectResponse{
			ID:                  record.projectID,
			Name:                record.name,
			CreatedAt:           firestoreCreatedAt(data["created_at"]),
			LastUsedAt:          firestoreTimestampString(data["last_used_at"]),
			Description:         projectDescriptionValue(data),
			DescriptionRevision: projectDescriptionRevision(data),
		}, record.userID, true
	}

	// Keep the historical user-list fallback for older real records whose
	// document suffix was a display label rather than the stored project ID.
	// Destructive/admin consumers use only the canonical classifier above.
	userID, docProjectID := splitProjectDocID(docID)
	if userID == "" {
		return handler.ProjectResponse{}, "", false
	}
	// Idempotency cache docs live in the same collection and share project_id with
	// the real project; skip them so list endpoints do not emit duplicate IDs.
	if isIdempotencyCacheDoc(docID, data) {
		return handler.ProjectResponse{}, "", false
	}
	projectID, _ := data["project_id"].(string)
	projectID = strings.TrimSpace(projectID)
	if projectID == "" {
		projectID = strings.TrimSpace(docProjectID)
	}
	if projectID == "" {
		return handler.ProjectResponse{}, "", false
	}

	name, _ := data["name"].(string)
	name = strings.TrimSpace(name)
	if name == "" {
		name = projectID
	}

	return handler.ProjectResponse{
		ID:                  projectID,
		Name:                name,
		CreatedAt:           firestoreCreatedAt(data["created_at"]),
		LastUsedAt:          firestoreTimestampString(data["last_used_at"]),
		Description:         projectDescriptionValue(data),
		DescriptionRevision: projectDescriptionRevision(data),
	}, userID, true
}

func projectDescriptionValue(data map[string]interface{}) string {
	value, _ := data["description"].(string)
	return value
}

func projectDescriptionRevision(data map[string]interface{}) int64 {
	_, revision, _ := projectDescriptionValues(data)
	return revision
}

// isIdempotencyCacheDoc reports whether a Firestore projects collection document is
// the init-project idempotency cache entry rather than the real project.
// Cache docs are stored at {userID}_{idempotencyKey} and still carry project_id.
func isIdempotencyCacheDoc(docID string, data map[string]interface{}) bool {
	kind, _, ok := classifyAdminProjectDoc(docID, data)
	return ok && kind == adminIdempotencyMarkerDoc
}

func firestoreCreatedAt(value interface{}) string {
	switch v := value.(type) {
	case time.Time:
		if !v.IsZero() {
			return v.UTC().Format(time.RFC3339)
		}
	case *time.Time:
		if v != nil && !v.IsZero() {
			return v.UTC().Format(time.RFC3339)
		}
	}
	return ""
}

func firestoreTimestampString(value interface{}) *string {
	valueString := firestoreCreatedAt(value)
	if valueString == "" {
		return nil
	}
	return &valueString
}

func projectTitleFromIndex(data []byte) string {
	frontmatter, _ := parseFrontmatter(string(data))
	title, _ := frontmatter["title"].(string)
	return strings.TrimSpace(title)
}

// Ready handles GET /api/v1/ready — returns 200 when the concept cache is warm
// for the requesting project, 503 otherwise.
//
//	@Summary		Readiness check
//	@Description	Requires Bearer authentication. Returns 200 when the concept cache is warm for the request scope. Returns 503 if project scope is missing, generated data is unavailable, or the cache is not ready. Authentication alone does not guarantee readiness; X-Project-ID does not establish project scope on this route.
//	@Tags			health
//	@Produce		json
//	@Success		200	{object}	handler.ReadyResponse
//	@Failure		503	{object}	handler.ReadyResponse
//	@Security		BearerAuth
//	@Router			/api/v1/ready [get]
func (h *Handler) Ready(c *gin.Context) {
	gcsClient, err := h.GetGCSClient(c)
	if err != nil {
		c.JSON(http.StatusServiceUnavailable, handler.ReadyResponse{
			Ready:   false,
			Message: "generated data unavailable",
		})
		return
	}
	prefix := gcsClient.Prefix()
	if h.cache == nil {
		c.JSON(http.StatusServiceUnavailable, handler.ReadyResponse{
			Ready:   false,
			Prefix:  prefix,
			Message: "concept cache is not configured",
		})
		return
	}
	if h.cache.IsReady(viewCacheKey(gcsClient)) {
		c.JSON(http.StatusOK, handler.ReadyResponse{
			Ready:  true,
			Prefix: prefix,
		})
		return
	}
	c.JSON(http.StatusServiceUnavailable, handler.ReadyResponse{
		Ready:    false,
		Prefix:   prefix,
		Prefixes: h.cache.Prefixes(),
		Message:  "concept cache not warm for this project",
	})
}

// Query handles POST /api/v1/query using the request's GCS scope.
//
//	@Summary		Search wiki content
//	@Description	Full-text search across sources and concepts. Requires an ordinary access token or Project Key in Authorization Bearer, together with a valid X-Project-ID. Mode "wiki" returns raw results, "full" adds AI-synthesized answer. Recovered optional AI failures include bounded ai_operation_failures with the source resolved for this request while retaining retrieval results. Model-prior full responses with insufficient_evidence/no_qualified_evidence include citations:[] and the model-prior evidence metadata; legacy nil citations remain omitted.
//	@Tags			search
//	@Accept			json
//	@Produce		json
//	@Param			request	body		handler.QueryRequest	true	"Search query and mode"
//	@Success		200		{object}	handler.QueryResponse
//	@Failure		400		{object}	handler.ErrorResponse
//	@Failure		500		{object}	handler.ErrorResponse
//	@Security		BearerAuth || ProjectHeader
//	@Router			/api/v1/query [post]
func (h *Handler) Query(c *gin.Context) {
	ctx, diagnostic := beginQueryDiagnostic(c.Request.Context(), "http", c.GetString("projectID"))
	c.Request = c.Request.WithContext(ctx)
	defer func() { diagnostic.finish(c.Writer.Status(), false) }()
	diagnostic.setStage("generation_resolution")
	gcsClient, profileSnapshot, err := h.queryStore(c)
	if err != nil {
		failure := queryStoreFailure(err)
		diagnostic.fail(failure)
		writeQueryProblem(c, failure, diagnostic.id)
		return
	}

	var req struct {
		handler.QueryRequest
		RequiredTagIDs []string `json:"required_tag_ids"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		failure := queryFailureFor("request_decode", err, gcsClient)
		diagnostic.fail(failure)
		writeQueryProblem(c, failure, diagnostic.id)
		return
	}
	queryText := strings.TrimSpace(req.Query)
	mode := req.Mode
	if mode == "" {
		mode = "wiki"
	}
	if queryText == "" {
		failure := queryFailureFor("request_validation", errors.New("q field is required"), gcsClient)
		diagnostic.fail(failure)
		writeQueryProblem(c, failure, diagnostic.id)
		return
	}

	response, identity, failure := h.executeQuery(c.Request.Context(), gcsClient, profileSnapshot, query.Request{
		Query: queryText, Mode: mode, RequiredTagIDs: req.RequiredTagIDs,
	}, c.GetString("userID"), c.GetString("projectID"))
	if failure != nil {
		diagnostic.fail(failure)
		writeQueryProblem(c, failure, diagnostic.id)
		return
	}
	if identity != nil {
		setQueryIdentityHeaders(c, identity)
		diagnostic.setGeneration(identity.GenerationID)
	}
	response.ContentGeneration = queryContentGeneration(c.Request.Context(), gcsClient, c.GetString("projectID"))
	diagnostic.succeed(response.Status, response.Reason, diagnostic.receipt.Receipt())
	c.JSON(http.StatusOK, response)
}

// QueryConfig exposes only the immutable configured runtime identity. It is
// public so deploy verification can use it without a user token.
func (h *Handler) QueryConfig(c *gin.Context) {
	provider, ok := h.queryExecutor.(query.RuntimeReadbackProvider)
	if !ok {
		c.JSON(http.StatusServiceUnavailable, handler.ErrorResponse{Error: "query runtime config is unavailable"})
		return
	}
	readback := provider.Readback()
	if readback.SchemaVersion == 0 {
		c.JSON(http.StatusServiceUnavailable, handler.ErrorResponse{Error: "query runtime config is unavailable"})
		return
	}
	build := buildinfo.Current()
	c.Header("Cache-Control", "no-store")
	c.JSON(http.StatusOK, handler.QueryConfigResponse{
		QueryConfig: handler.PublicQueryConfigFromReadback(readback),
		Build:       handler.QueryConfigBuildInfo{Commit: build.Commit, Service: build.Service, Revision: build.Revision},
	})
}

// ListSources handles GET /api/v1/sources using the request's GCS scope.
//
//	@Summary		List compiled sources and pending raw files
//	@Description	Returns compiled wiki sources plus pending raw rows that have not been compiled.
//	@Tags			sources
//	@Produce		json
//	@Success		200		{object}	handler.SourcesListResponse
//	@Failure		500		{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Security		ProjectHeader
//	@Router			/api/v1/sources [get]
func (h *Handler) ListSources(c *gin.Context) {
	ctx := c.Request.Context()

	gcsClient, err := h.GetGCSClient(c)
	if err != nil {
		observability.WriteDataJSON(c, http.StatusInternalServerError, handler.ErrorResponse{Error: "generated data unavailable"})
		return
	}

	sources, err := listSourcesCacheFirst(ctx, gcsClient)
	if err != nil {
		observability.WriteDataJSON(c, http.StatusInternalServerError, handler.ErrorResponse{Error: "generated data unavailable"})
		return
	}
	if err := addWikiPageIDsFromIDMap(ctx, gcsClient, sources, "source"); err != nil {
		observability.WriteDataJSON(c, http.StatusInternalServerError, handler.ErrorResponse{Error: "generated data unavailable"})
		return
	}
	if missingSourceRawPath(sources) {
		key := viewCacheKey(gcsClient)
		if err := h.hydrateLegacySourceMetadata(ctx, gcsClient, sources, key); err != nil {
			observability.WriteDataJSON(c, http.StatusInternalServerError, handler.ErrorResponse{Error: "generated data unavailable"})
			return
		}
	}
	validateCtx, validateSpan := observability.StartDataPhase(ctx, "validate")
	if sources, _, err = sourceLifecycle(validateCtx, gcsClient, sources); err != nil {
		observability.FinishDataSpan(validateSpan, observability.DataErrorOutcome(err))
		observability.WriteDataJSON(c, http.StatusInternalServerError, handler.ErrorResponse{Error: "generated data unavailable"})
		return
	}
	observability.SetDataCount(validateSpan, "items", int64(len(sources)))
	observability.FinishDataSpan(validateSpan, "success")
	if sources == nil {
		sources = []gcs.WikiPage{}
	}

	observability.WriteDataJSON(c, http.StatusOK, handler.SourcesListResponse{Sources: sources, Count: len(sources)})
}

// hydrateLegacySourceMetadata shares the one-per-project fallback for id maps
// produced before source_meta existed. Both listing and quota evaluation must
// use it so a legacy project never re-scans source Markdown on every request.
func (h *Handler) hydrateLegacySourceMetadata(ctx context.Context, reader sourceListReader, sources []gcs.WikiPage, key string) error {
	legacy := h.listCacheGet(key).legacySourceMeta
	_, cacheSpan := observability.StartDataPhase(ctx, "cache")
	observability.SetDataCacheHit(cacheSpan, len(legacy) > 0)
	if len(legacy) == 0 {
		observability.FinishDataSpan(cacheSpan, "cache_miss")
		readCtx, readSpan := observability.StartDataPhase(ctx, "read")
		listed, err := reader.ListSources(readCtx)
		if err != nil {
			observability.FinishDataSpan(readSpan, observability.DataErrorOutcome(err))
			return err
		}
		observability.SetDataCount(readSpan, "items", int64(len(listed)))
		observability.FinishDataSpan(readSpan, "success")
		legacy = listed
		h.listCacheSet(key, func(cache *cachedLists) { cache.legacySourceMeta = cloneWikiPages(listed) })
	} else {
		observability.FinishDataSpan(cacheSpan, "cache_hit")
	}
	hydrateSourceMetadata(sources, legacy)
	return nil
}

func missingSourceRawPath(sources []gcs.WikiPage) bool {
	for _, source := range sources {
		if strings.TrimSpace(source.RawPath) == "" {
			return true
		}
	}
	return false
}

type sourceListReader interface {
	ListSourcesFromCache(context.Context) ([]gcs.WikiPage, error)
	ListSources(context.Context) ([]gcs.WikiPage, error)
}

type conceptListReader interface {
	ListConceptsFromCache(context.Context) ([]gcs.WikiPage, error)
	ListConcepts(context.Context, bool) ([]gcs.WikiPage, error)
}

func listSourcesCacheFirst(ctx context.Context, reader sourceListReader) ([]gcs.WikiPage, error) {
	cacheCtx, cacheSpan := observability.StartDataPhase(ctx, "cache")
	sources, err := reader.ListSourcesFromCache(cacheCtx)
	if err == nil {
		observability.SetDataCacheHit(cacheSpan, true)
		observability.SetDataCount(cacheSpan, "items", int64(len(sources)))
		observability.FinishDataSpan(cacheSpan, "cache_hit")
		return sources, nil
	}
	if errors.Is(err, storage.ErrObjectNotExist) {
		observability.SetDataCacheHit(cacheSpan, false)
		observability.FinishDataSpan(cacheSpan, "cache_miss")
		readCtx, readSpan := observability.StartDataPhase(ctx, "read")
		sources, err := reader.ListSources(readCtx)
		if err != nil {
			observability.FinishDataSpan(readSpan, observability.DataErrorOutcome(err))
			return nil, err
		}
		observability.SetDataCount(readSpan, "items", int64(len(sources)))
		observability.FinishDataSpan(readSpan, "success")
		return sources, nil
	}
	observability.FinishDataSpan(cacheSpan, observability.DataErrorOutcome(err))
	return nil, err
}

func listConceptsCacheFirst(ctx context.Context, reader conceptListReader, includeDrafts bool) ([]gcs.WikiPage, error) {
	cacheCtx, cacheSpan := observability.StartDataPhase(ctx, "cache")
	concepts, err := reader.ListConceptsFromCache(cacheCtx)
	if err == nil {
		observability.SetDataCacheHit(cacheSpan, true)
		observability.SetDataCount(cacheSpan, "items", int64(len(concepts)))
		observability.FinishDataSpan(cacheSpan, "cache_hit")
		return concepts, nil
	}
	if errors.Is(err, storage.ErrObjectNotExist) {
		observability.SetDataCacheHit(cacheSpan, false)
		observability.FinishDataSpan(cacheSpan, "cache_miss")
		readCtx, readSpan := observability.StartDataPhase(ctx, "read")
		concepts, err := reader.ListConcepts(readCtx, includeDrafts)
		if err != nil {
			observability.FinishDataSpan(readSpan, observability.DataErrorOutcome(err))
			return nil, err
		}
		observability.SetDataCount(readSpan, "items", int64(len(concepts)))
		observability.FinishDataSpan(readSpan, "success")
		return concepts, nil
	}
	observability.FinishDataSpan(cacheSpan, observability.DataErrorOutcome(err))
	return nil, err
}

func addWikiPageIDsFromIDMap(ctx context.Context, reader indexReader, pages []gcs.WikiPage, pageType string) error {
	readCtx, readSpan := observability.StartDataPhase(ctx, "read")
	data, err := reader.ReadFile(readCtx, idMapPath)
	if err != nil {
		if errors.Is(err, storage.ErrObjectNotExist) {
			observability.FinishDataSpan(readSpan, "success")
			return nil
		}
		observability.FinishDataSpan(readSpan, observability.DataErrorOutcome(err))
		return fmt.Errorf("read id map: %w", err)
	}
	observability.FinishDataSpan(readSpan, "success")

	source, err := wikiindex.DecodeIDMap(data)
	if err != nil {
		return fmt.Errorf("decode id map: %w", err)
	}
	switch pageType {
	case "concept":
		mergeWikiPageIDs(pages, source.Concept)
	case "source":
		mergeWikiPageIDs(pages, source.Source)
		mergeSourceMetadata(pages, source.SourceMeta)
	default:
		return fmt.Errorf("unknown wiki page type: %s", pageType)
	}
	return nil
}

func mergeSourceMetadata(pages []gcs.WikiPage, entries map[string]wikiindex.SourceMeta) {
	if len(pages) == 0 || len(entries) == 0 {
		return
	}
	bySlug := make(map[string]wikiindex.SourceMeta, len(entries))
	for _, meta := range entries {
		if slug := strings.TrimSpace(meta.Slug); slug != "" {
			bySlug[slug] = meta
		}
	}
	for i := range pages {
		meta, ok := bySlug[pages[i].Slug]
		if !ok {
			continue
		}
		if pages[i].RawPath == "" {
			pages[i].RawPath = strings.TrimSpace(meta.SourceFile)
		}
		if pages[i].Title == pages[i].Slug && strings.TrimSpace(meta.Title) != "" {
			pages[i].Title = strings.TrimSpace(meta.Title)
		}
	}
}

func hydrateSourceMetadata(pages, metadata []gcs.WikiPage) {
	bySlug := make(map[string]gcs.WikiPage, len(metadata))
	for _, page := range metadata {
		bySlug[page.Slug] = page
	}
	for i := range pages {
		if page, ok := bySlug[pages[i].Slug]; ok {
			pages[i].RawPath = page.RawPath
			if pages[i].Title == pages[i].Slug {
				pages[i].Title = page.Title
			}
		}
	}
}

func mergeWikiPageIDs(pages []gcs.WikiPage, entries map[string]string) {
	if len(pages) == 0 || len(entries) == 0 {
		return
	}

	idsBySlug := make(map[string]string, len(entries))
	for id, slug := range entries {
		id = strings.TrimSpace(id)
		slug = strings.TrimSpace(slug)
		if id == "" || slug == "" {
			continue
		}
		idsBySlug[slug] = id
	}

	for i := range pages {
		if strings.TrimSpace(pages[i].ID) != "" {
			continue
		}
		if id := idsBySlug[pages[i].Slug]; id != "" {
			pages[i].ID = id
		}
	}
}

// GetSource handles GET /api/v1/sources/:slug using the request's GCS scope.
//
//	@Summary		Get a source by slug
//	@Description	Returns full content (frontmatter + body) for a wiki source.
//	@Tags			sources
//	@Produce		json
//	@Param			slug	path		string	true	"Source slug"
//	@Success		200		{object}	handler.SourceDetailResponse
//	@Failure		404		{object}	handler.ErrorResponse
//	@Failure		500		{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Security		ProjectHeader
//	@Router			/api/v1/sources/{slug} [get]
func (h *Handler) GetSource(c *gin.Context) {
	gcsClient, err := h.GetGCSClient(c)
	if err != nil {
		observability.WriteDataJSON(c, http.StatusInternalServerError, handler.ErrorResponse{Error: generatedDataUnavailableMessage})
		return
	}

	// net/http has decoded the request path once. Keep literal %xx text intact.
	slug := c.Param("id")
	if h.handleIDRoutedPage(c, gcsClient, "source", slug) {
		return
	}
	readCtx, readSpan := observability.StartDataPhase(c.Request.Context(), "read")
	page, data, err := gcsClient.GetPage(readCtx, slug, "sources")
	if err != nil {
		observability.FinishDataSpan(readSpan, observability.DataErrorOutcome(err))
		writeGeneratedReadError(c, err, "source not found: "+slug)
		return
	}
	observability.FinishDataSpan(readSpan, "success")
	responseCtx, responseSpan := observability.StartDataPhase(c.Request.Context(), "response")
	c.Request = c.Request.WithContext(responseCtx)
	if rewritten, ok := h.rewriteMarkdownForResponse(c, gcsClient, data); ok {
		data = rewritten
	} else {
		observability.FinishDataSpan(responseSpan, "response_failure")
		observability.SetDataOperationOutcome(c.Request.Context(), "response_failure")
		return
	}

	response, err := h.sourceDetailResponse(c, gcsClient, *page, data)
	if err != nil {
		if isFrontmatterSerializeError(err) {
			observability.SetDataOperationOutcome(c.Request.Context(), "response_failure")
			writeFrontmatterSerializeError(c, err)
			observability.FinishDataSpan(responseSpan, "response_failure")
			return
		}
		observability.WriteDataFailureJSONInSpan(c, responseSpan, http.StatusInternalServerError, handler.ErrorResponse{Error: "generated data unavailable"})
		return
	}
	writeJSONInDataResponse(c, responseSpan, http.StatusOK, response)
}

// ListConcepts handles GET /api/v1/concepts using the request's GCS scope.
//
//	@Summary		List wiki concepts
//	@Description	Returns published wiki concepts by default. Set include_drafts=true to include draft concepts.
//	@Tags			concepts
//	@Produce		json
//	@Param			include_drafts	query	bool	false	"Include draft concepts"	default(false)
//	@Success		200				{object}	handler.ConceptsListResponse
//	@Failure		400				{object}	handler.ErrorResponse
//	@Failure		500				{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Security		ProjectHeader
//	@Router			/api/v1/concepts [get]
func (h *Handler) ListConcepts(c *gin.Context) {
	ctx := c.Request.Context()

	_, inputSpan := observability.StartDataPhase(ctx, "input")
	includeDrafts, err := strconv.ParseBool(c.DefaultQuery("include_drafts", "false"))
	if err != nil {
		observability.FinishDataSpan(inputSpan, "rejected")
		observability.WriteDataJSON(c, http.StatusBadRequest, handler.ErrorResponse{Error: "include_drafts must be a boolean"})
		return
	}
	observability.FinishDataSpan(inputSpan, "success")

	gcsClient, err := h.GetGCSClient(c)
	if err != nil {
		observability.WriteDataJSON(c, http.StatusInternalServerError, handler.ErrorResponse{Error: "generated data unavailable"})
		return
	}

	concepts, err := listConceptsCacheFirst(ctx, gcsClient, includeDrafts)
	if err != nil {
		observability.WriteDataJSON(c, http.StatusInternalServerError, handler.ErrorResponse{Error: "generated data unavailable"})
		return
	}
	if metadataReader, ok := gcsClient.(interface {
		PopulateConceptObjectUpdatedAt(context.Context, []gcs.WikiPage) []gcs.WikiPage
	}); ok {
		concepts = metadataReader.PopulateConceptObjectUpdatedAt(ctx, concepts)
	}
	if err := addWikiPageIDsFromIDMap(ctx, gcsClient, concepts, "concept"); err != nil {
		observability.WriteDataJSON(c, http.StatusInternalServerError, handler.ErrorResponse{Error: "generated data unavailable"})
		return
	}
	if concepts == nil {
		concepts = []gcs.WikiPage{}
	}

	_, responseSpan := observability.StartDataPhase(ctx, "response")
	observability.SetDataCount(responseSpan, "items", int64(len(concepts)))
	observability.WriteDataJSONInSpan(c, responseSpan, http.StatusOK, handler.ConceptsListResponse{Concepts: concepts, Count: len(concepts)})
}

// GetConcept handles GET /api/v1/concepts/:slug using the request's GCS scope.
//
//	@Summary		Get a concept by slug
//	@Description	Returns full content (frontmatter + body) for a wiki concept.
//	@Tags			concepts
//	@Produce		json
//	@Param			slug	path		string	true	"Concept slug"
//	@Success		200		{object}	handler.ConceptDetailResponse
//	@Failure		404		{object}	handler.ErrorResponse
//	@Failure		500		{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Security		ProjectHeader
//	@Router			/api/v1/concepts/{slug} [get]
func (h *Handler) GetConcept(c *gin.Context) {
	gcsClient, err := h.GetGCSClient(c)
	if err != nil {
		observability.WriteDataJSON(c, http.StatusInternalServerError, handler.ErrorResponse{Error: "generated data unavailable"})
		return
	}

	// net/http has decoded the request path once. Keep literal %xx text intact.
	slug := c.Param("id")
	if h.handleIDRoutedPage(c, gcsClient, "concept", slug) {
		return
	}
	readCtx, readSpan := observability.StartDataPhase(c.Request.Context(), "read")
	page, data, err := gcsClient.GetPage(readCtx, slug, "concepts")
	if err != nil {
		observability.FinishDataSpan(readSpan, observability.DataErrorOutcome(err))
		writeGeneratedReadError(c, err, "concept not found: "+slug)
		return
	}
	observability.FinishDataSpan(readSpan, "success")
	responseCtx, responseSpan := observability.StartDataPhase(c.Request.Context(), "response")
	c.Request = c.Request.WithContext(responseCtx)
	// Set ID from id_map
	if page.ID == "" {
		pages := []gcs.WikiPage{*page}
		_ = addWikiPageIDsFromIDMap(c.Request.Context(), gcsClient, pages, "concept")
		page.ID = pages[0].ID
	}
	if rewritten, ok := h.rewriteMarkdownForResponse(c, gcsClient, data); ok {
		data = rewritten
	} else {
		observability.FinishDataSpan(responseSpan, "response_failure")
		observability.SetDataOperationOutcome(c.Request.Context(), "response_failure")
		return
	}

	frontmatter, body, err := parseFrontmatterJSON(string(data))
	if err != nil {
		observability.SetDataOperationOutcome(c.Request.Context(), "response_failure")
		writeFrontmatterSerializeError(c, err)
		observability.FinishDataSpan(responseSpan, "response_failure")
		return
	}
	relations, err := h.resolveWikiRelations(c.Request.Context(), gcsClient, "concept", *page, frontmatter)
	if err != nil {
		observability.WriteDataFailureJSONInSpan(c, responseSpan, http.StatusInternalServerError, handler.ErrorResponse{Error: "generated data unavailable"})
		return
	}
	relatedConcepts, relatedSources := relations.responseFields()
	writeJSONInDataResponse(c, responseSpan, http.StatusOK, handler.ConceptDetailResponse{
		Slug:            slug,
		ID:              page.ID,
		Title:           slug,
		Type:            "concept",
		Status:          page.Status,
		Frontmatter:     frontmatter,
		Body:            body,
		Raw:             string(data),
		RelatedConcepts: relatedConcepts,
		RelatedSources:  relatedSources,
	})
}

// Import handles POST /api/v1/import.
//
//	@Summary		Import bookmarks
//	@Description	Accepts a list of URLs to import (Phase 2 — placeholder).
//	@Tags			import
//	@Accept			json
//	@Produce		json
//	@Param			body	body		handler.ImportRequest	true	"URLs to import"
//	@Success		200		{object}	handler.ImportResponse
//	@Failure		400		{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Security		ProjectHeader
//	@Router			/api/v1/import [post]
func (h *Handler) Import(c *gin.Context) {
	inputCtx, inputSpan := observability.StartDataPhase(c.Request.Context(), "input")
	var req handler.ImportRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		observability.FinishDataSpan(inputSpan, "rejected")
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "urls array is required"})
		return
	}
	observability.SetDataCount(inputSpan, "items", int64(len(req.URLs)))
	observability.FinishDataSpan(inputSpan, "success")

	_, placeholderSpan := observability.StartDataPhase(inputCtx, "placeholder")
	observability.SetDataCount(placeholderSpan, "items", int64(len(req.URLs)))
	observability.FinishDataSpan(placeholderSpan, "placeholder")
	observability.SetDataOperationOutcome(inputCtx, "placeholder")
	c.JSON(http.StatusOK, handler.ImportResponse{
		Message:  "Bookmark import — Phase 2 (not yet implemented)",
		Received: len(req.URLs),
		URLs:     req.URLs,
	})
}

// PipelineRun handles POST /api/v1/pipeline/run.
func (h *Handler) PipelineRun(c *gin.Context) {
	projectID := c.GetString("projectID")
	if projectID == "" {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "project is required"})
		return
	}
	userID := c.GetString("userID")
	if userID == "" {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "user is required"})
		return
	}
	h.pipelineRunForMode(c, userID, projectID, pipelinequota.ModeIncremental)
}

func (h *Handler) PipelineRetry(c *gin.Context) {
	userID := strings.TrimSpace(c.GetString("userID"))
	projectID := strings.TrimSpace(c.GetString("projectID"))
	if userID == "" {
		c.JSON(http.StatusUnauthorized, handler.ErrorResponse{Error: "user not authenticated"})
		return
	}
	if projectID == "" {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "project is required"})
		return
	}
	var request struct {
		IntentID string `json:"intent_id"`
	}
	if err := json.NewDecoder(io.LimitReader(c.Request.Body, 4096)).Decode(&request); err != nil || !auth.ValidPathSegment(strings.TrimSpace(request.IntentID)) {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "invalid Pipeline intent ID"})
		return
	}
	request.IntentID = strings.TrimSpace(request.IntentID)
	intentStore, ok := h.effectiveQuotaStore().(pipelineIntentQuotaStore)
	if !ok {
		c.JSON(http.StatusServiceUnavailable, handler.ErrorResponse{Error: pipelineUnavailableMessage})
		return
	}
	prior, exists, err := intentStore.GetPipelineIntent(c.Request.Context(), userID, projectID, request.IntentID)
	if err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: pipelineStatusUnavailableMessage})
		return
	}
	if !exists {
		c.JSON(http.StatusNotFound, handler.ErrorResponse{Error: "Pipeline intent not found"})
		return
	}
	if prior.IntentStatus != "failed" {
		c.JSON(http.StatusConflict, handler.ErrorResponse{Error: "Only a confirmed failed Pipeline run can be retried"})
		return
	}
	h.pipelineRunForModeWithSource(c, userID, projectID, prior.CompileMode, prior.ID)
}

func (h *Handler) pipelineRunForMode(c *gin.Context, userID, projectID string, mode pipelinequota.ExecutionMode) {
	h.pipelineRunForModeWithSource(c, userID, projectID, mode, "")
}

func (h *Handler) pipelineRunForModeWithSource(c *gin.Context, userID, projectID string, mode pipelinequota.ExecutionMode, sourceIntentID string) {
	ctx, root := observability.StartPipelineSpan(c.Request.Context(), "pipeline.submit")
	c.Request = c.Request.WithContext(ctx)
	rootOutcome := "failure"
	defer func() { observability.FinishPipelineSpan(root, rootOutcome) }()
	reservationID, err := newPipelineReservationID()
	if err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: pipelineUnavailableMessage})
		return
	}
	evaluateCtx, evaluateSpan := observability.StartPipelineSpan(ctx, "pipeline.quota.evaluate")
	var intentStore pipelineIntentQuotaStore
	if candidate, ok := h.effectiveQuotaStore().(pipelineIntentQuotaStore); ok {
		intentStore = candidate
	}
	if sourceIntentID != "" && intentStore == nil {
		c.JSON(http.StatusServiceUnavailable, handler.ErrorResponse{Error: pipelineUnavailableMessage})
		return
	}
	var snap pipelinequota.Snapshot
	var reserved bool
	if intentStore != nil {
		if sourceIntentID == "" {
			snap, reserved, err = h.reservePipelineIntent(evaluateCtx, userID, projectID, reservationID, mode, intentStore)
		} else {
			snap, reserved, err = h.reservePipelineIntentRetry(evaluateCtx, userID, projectID, reservationID, sourceIntentID, mode, intentStore)
		}
	} else {
		snap, reserved, err = h.evaluateQuotaForMode(evaluateCtx, userID, projectID, reservationID, mode)
	}
	observability.FinishPipelineSpan(evaluateSpan, pipelineTraceOutcome(err))
	if err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{
			Error: pipelineUnavailableMessage,
		})
		return
	}
	// Post-reserve snapshots re-evaluate the *next* run and often have Allowed=false
	// (cooldown). Use reserved for the accept path; only block when nothing was reserved
	// and the pre-reserve evaluation denied the run. Unenforced (no store) is Allowed + !reserved.
	if !reserved && !snap.Allowed {
		c.JSON(httpStatusForReason(snap.Reason), gin.H{
			"error": fmt.Sprintf("pipeline blocked: %s", snap.Reason),
			"quota": snap,
		})
		return
	}
	if intentStore != nil && reserved {
		reservation, exists, readErr := intentStore.GetPipelineIntent(ctx, userID, projectID, reservationID)
		if readErr != nil || !exists {
			log.Print("accepted pipeline intent readback pending reconciliation")
			c.JSON(http.StatusAccepted, gin.H{
				"status": "accepted", "command": "run", "project_id": projectID,
				"intent_id": reservationID, "intent_status": "unknown", "compile_mode": mode, "quota": snap,
			})
			rootOutcome = "pending"
			return
		}
		if workErr := h.ensurePipelineIntentWork(ctx, reservation); workErr != nil {
			log.Print("accepted pipeline intent scheduling pending reconciliation")
		}
		executionID := ""
		intentStatus := reservation.IntentStatus
		if reservation.IntentStatus == "ready" {
			executionID, intentStatus, err = h.startPipelineIntent(ctx, intentStore, reservation)
			if err != nil {
				log.Print("accepted pipeline intent continuation pending reconciliation")
			}
		}
		message := ""
		if intentStatus == "preparing" {
			message = "Preparing Profile guidance; the Pipeline will continue automatically."
		} else if intentStatus == "invocation_unknown" || intentStatus == "invoking" {
			message = "Checking whether the Pipeline started. Return later to see the result."
		} else if intentStatus == "failed" {
			latest, found, statusErr := intentStore.GetPipelineIntent(ctx, userID, projectID, reservationID)
			if statusErr == nil && found {
				message = latest.IntentErrorMessage
			}
		} else if intentStatus == "compiling" {
			message = "Pipeline started."
		}
		c.JSON(http.StatusAccepted, gin.H{
			"status": "accepted", "command": "run", "project_id": projectID,
			"execution_id": executionID, "intent_id": reservationID, "intent_status": intentStatus,
			"compile_mode": mode, "quota": snap, "message": message,
		})
		rootOutcome = "accepted"
		return
	}

	quotaReservationID := ""
	if reserved {
		quotaReservationID = reservationID
	}
	cleanRebuild := mode == pipelinequota.ModeFull
	executionID, err := h.invokePipelineJobStageWithReservation(ctx, userID, projectID, cleanRebuild, pipelineStageFull, quotaReservationID)
	if err != nil {
		if errors.Is(err, errPipelineInvocationOutcomeUnknown) {
			rootOutcome = "pending"
		}
		if reserved && !errors.Is(err, errPipelineInvocationOutcomeUnknown) {
			recoveryCtx, cancelRecovery := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancelRecovery()
			if qs := h.effectiveQuotaStore(); qs != nil {
				recoveryCtx, recoverySpan := observability.StartPipelineSpan(recoveryCtx, "pipeline.invoke.recovery")
				_, settleErr := qs.SettleQuotaReservation(recoveryCtx, reservationID, "FAILED")
				if settleErr != nil {
					log.Print("pipeline quota refund failed")
					evidenceCtx, cancelEvidence := context.WithTimeout(context.Background(), 10*time.Second)
					evidenceErr := h.writeConfirmedPipelineInvokeFailure(evidenceCtx, userID, projectID, reservationID, "")
					cancelEvidence()
					if evidenceErr != nil {
						log.Print("pipeline invoke failure recovery evidence unavailable")
					}
				}
				observability.FinishPipelineSpan(recoverySpan, pipelineTraceOutcome(settleErr))
			}
		}
		if errors.Is(err, auth.ErrAccountInactive) {
			c.JSON(http.StatusForbidden, handler.ErrorResponse{Error: err.Error()})
			return
		}
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{
			Error: pipelineUnavailableMessage,
		})
		return
	}
	if reserved && h.localPipeline == nil {
		if qs := h.effectiveQuotaStore(); qs != nil {
			linkCtx, linkSpan := observability.StartPipelineSpan(ctx, "pipeline.reservation.link")
			linkErr := qs.LinkQuotaReservation(linkCtx, reservationID, executionID)
			linkOutcome := "success"
			if linkErr != nil {
				linkOutcome = "degraded"
				// The ID is also present in the Cloud Run execution environment, so
				// background reconciliation can repair this link after a transient write failure.
				log.Print("pipeline quota reservation link pending reconciliation")
			}
			observability.FinishPipelineSpan(linkSpan, linkOutcome)
		}
	}

	c.JSON(http.StatusAccepted, gin.H{
		"status":       "accepted",
		"command":      "run",
		"project_id":   projectID,
		"execution_id": executionID,
		"compile_mode": mode,
		"quota":        snap,
	})
	rootOutcome = "accepted"
}

func pipelineTraceOutcome(err error) string {
	if err == nil {
		return "success"
	}
	if errors.Is(err, context.DeadlineExceeded) {
		return "timeout"
	}
	if errors.Is(err, context.Canceled) {
		return "canceled"
	}
	return "failure"
}

// Pipeline stage identifiers for Cloud Run job overrides. TASK_TYPE stays
// "pipeline" so ownership / already_running matching remains uniform; STAGE
// discriminates full run vs single-stage repairs.
const (
	pipelineStageFull             = "full"
	pipelineStageSuggestedQueries = "suggested-queries"
	pipelineStageEnvName          = "PIPELINE_STAGE"
	pipelineReservationEnvName    = "PIPELINE_RESERVATION_ID"
	pipelineAttemptEnvName        = "PIPELINE_ATTEMPT_ID"
)

// invokePipelineJob starts the shared Cloud Run pipeline job for userID/projectID.
// Used by both user PipelineRun and AdminPipelineTrigger.
// cleanRebuild is opt-in; false preserves prior generation materialization.
// stage selects worker entrypoint: empty/"full" runs the full Synto pipeline;
// "suggested-queries" regenerates query chips only.
func (h *Handler) invokePipelineJob(ctx context.Context, userID, projectID string, cleanRebuild bool) (executionID string, err error) {
	return h.invokePipelineJobStage(ctx, userID, projectID, cleanRebuild, pipelineStageFull)
}

func (h *Handler) invokePipelineJobStage(ctx context.Context, userID, projectID string, cleanRebuild bool, stage string) (executionID string, err error) {
	return h.invokePipelineJobStageWithReservation(ctx, userID, projectID, cleanRebuild, stage, "")
}

func confirmedPipelineInvocationRejection(statusCode int) bool {
	switch statusCode {
	case http.StatusBadRequest, http.StatusUnauthorized, http.StatusForbidden,
		http.StatusNotFound, http.StatusMethodNotAllowed, http.StatusGone,
		http.StatusRequestEntityTooLarge, http.StatusUnsupportedMediaType,
		http.StatusUnprocessableEntity:
		return true
	default:
		// Timeouts, throttling, conflicts, redirects, and server errors can be
		// produced after the request crossed the provider's admission boundary.
		return false
	}
}

func (h *Handler) invokePipelineJobStageWithReservation(ctx context.Context, userID, projectID string, cleanRebuild bool, stage, reservationID string) (executionID string, err error) {
	return h.invokePipelineJobStageWithAttempt(ctx, userID, projectID, cleanRebuild, stage, reservationID, reservationID)
}

func (h *Handler) invokePipelineJobStageWithAttempt(ctx context.Context, userID, projectID string, cleanRebuild bool, stage, reservationID, attemptID string) (executionID string, err error) {
	return h.invokePipelineJobStageWithAttemptAndEnvironment(ctx, userID, projectID, cleanRebuild, stage, reservationID, attemptID, nil)
}

func (h *Handler) invokePipelineJobStageWithAttemptAndEnvironment(ctx context.Context, userID, projectID string, cleanRebuild bool, stage, reservationID, attemptID string, extraEnv map[string]string) (executionID string, err error) {
	ctx, invokeSpan := observability.StartPipelineSpan(ctx, "pipeline.job.invoke")
	defer func() {
		outcome := pipelineTraceOutcome(err)
		if err == nil {
			outcome = "accepted"
		} else if errors.Is(err, errPipelineInvocationOutcomeUnknown) {
			outcome = "pending"
		}
		observability.FinishPipelineSpan(invokeSpan, outcome)
	}()
	// This is the admission boundary, shared by user and admin triggers. A job
	// admitted before suspension may finish; workers/publication remain unchanged.
	if h.accountLookup != nil {
		admissionCtx, admissionSpan := observability.StartPipelineSpan(ctx, "pipeline.admission")
		user, lookupErr := h.accountLookup(admissionCtx, userID)
		observability.FinishPipelineSpan(admissionSpan, pipelineTraceOutcome(lookupErr))
		if lookupErr != nil {
			return "", auth.ErrAccountUnavailable
		}
		if !user.Active() {
			return "", auth.ErrAccountInactive
		}
	}
	stage = strings.TrimSpace(stage)
	if stage == "" {
		stage = pipelineStageFull
	}
	args, err := workerArgsForStage(stage)
	if err != nil {
		return "", err
	}
	if cleanRebuild && stage != pipelineStageFull {
		return "", fmt.Errorf("clean_rebuild is only valid for full pipeline stage")
	}
	if h.localPipeline != nil {
		if len(extraEnv) > 0 {
			executor, ok := h.localPipeline.(interface {
				StartWithAttemptAndEnvironment(context.Context, string, string, string, bool, string, string, map[string]string) (string, error)
			})
			if !ok {
				return "", errors.New("local Pipeline executor cannot run the requested operation")
			}
			return executor.StartWithAttemptAndEnvironment(ctx, userID, projectID, stage, cleanRebuild, reservationID, attemptID, extraEnv)
		}
		if executor, ok := h.localPipeline.(interface {
			StartWithAttempt(context.Context, string, string, string, bool, string, string) (string, error)
		}); ok {
			return executor.StartWithAttempt(ctx, userID, projectID, stage, cleanRebuild, reservationID, attemptID)
		}
		if attemptID != "" && attemptID != reservationID {
			return "", errors.New("local pipeline executor cannot fence reservation attempts")
		}
		return h.localPipeline.Start(ctx, userID, projectID, stage, cleanRebuild, reservationID)
	}

	token, err := h.getMetadataAccessToken(ctx)
	if err != nil {
		return "", err
	}

	env := []gin.H{
		{"name": "USER_ID", "value": userID},
		{"name": "PROJECT_ID", "value": projectID},
		// Keep TASK_TYPE=pipeline for ownership matching across stages.
		{"name": "TASK_TYPE", "value": "pipeline"},
		{"name": pipelineStageEnvName, "value": stage},
	}
	for key, value := range extraEnv {
		switch key {
		case "LWC_CONCEPT_RESOLVE_JSON", "LWC_CONFLICT_STORAGE_VIEW":
			env = append(env, gin.H{"name": key, "value": value})
		default:
			return "", errors.New("unsupported Pipeline worker environment override")
		}
	}
	if h.pipelineWorkerServiceAccount != "" && h.pipelineWorkerAudience != "" {
		resolverURL := strings.TrimRight(h.pipelineWorkerAudience, "/") + "/internal/pipeline/llm-profile"
		env = append(env,
			gin.H{"name": "LWC_PROFILE_RESOLVER_URL", "value": resolverURL},
			gin.H{"name": "LWC_PROFILE_RESOLVER_AUDIENCE", "value": h.pipelineWorkerAudience},
		)
	}
	if reservationID != "" {
		env = append(env, gin.H{"name": pipelineReservationEnvName, "value": reservationID})
		if attemptID == "" {
			attemptID = reservationID
		}
		env = append(env, gin.H{"name": pipelineAttemptEnvName, "value": attemptID})
	}
	if cleanRebuild {
		// Worker treats only explicit true as clean rebuild; omitted means false.
		env = append(env, gin.H{"name": "CLEAN_REBUILD", "value": "true"})
	}
	env = append(env, gin.H{"name": "LWC_TRACEPARENT", "value": observability.TraceParentFromContext(ctx)})
	env = append(env, gin.H{"name": "LWC_REQUEST_ID", "value": observability.RequestIDFromContext(ctx)})
	body, err := json.Marshal(gin.H{
		"overrides": gin.H{
			"containerOverrides": []gin.H{
				{
					"args": args,
					"env":  env,
				},
			},
		},
	})
	if err != nil {
		return "", err
	}

	runURL := h.pipelineJobURL()
	runReq, err := http.NewRequestWithContext(ctx, http.MethodPost, runURL, bytes.NewReader(body))
	if err != nil {
		return "", err
	}
	runReq.Header.Set("Authorization", "Bearer "+token)
	runReq.Header.Set("Content-Type", "application/json")

	resp, err := h.pipelineHTTPClient().Do(runReq)
	if err != nil {
		return "", fmt.Errorf("%w: %v", errPipelineInvocationOutcomeUnknown, err)
	}
	defer resp.Body.Close()
	responseBody, err := io.ReadAll(resp.Body)
	if err != nil {
		return "", fmt.Errorf("%w: %v", errPipelineInvocationOutcomeUnknown, err)
	}
	if resp.StatusCode < http.StatusOK || resp.StatusCode >= http.StatusMultipleChoices {
		if confirmedPipelineInvocationRejection(resp.StatusCode) {
			return "", fmt.Errorf("pipeline invocation was rejected with HTTP status %d", resp.StatusCode)
		}
		return "", fmt.Errorf("%w: Cloud Run returned HTTP status %d", errPipelineInvocationOutcomeUnknown, resp.StatusCode)
	}
	executionID, err = cloudRunExecutionIDFromRunResponse(responseBody)
	if err != nil {
		return "", fmt.Errorf("%w: %v", errPipelineInvocationOutcomeUnknown, err)
	}
	return executionID, nil
}

func workerArgsForStage(stage string) ([]string, error) {
	switch stage {
	case pipelineStageFull:
		return []string{"run", defaultWorkerCommands}, nil
	case pipelineStageSuggestedQueries:
		return []string{"suggested-queries"}, nil
	default:
		return nil, fmt.Errorf("unsupported pipeline stage %q", stage)
	}
}

type cloudRunJobRunResponse struct {
	Name     string `json:"name"`
	Metadata struct {
		Execution string `json:"execution"`
		Name      string `json:"name"`
	} `json:"metadata"`
	Response struct {
		Name string `json:"name"`
	} `json:"response"`
}

type pipelineStatusResponse struct {
	LastExecution      *handler.PipelineExecutionResponse       `json:"last_execution"`
	PipelineIntent     *handler.PipelineIntentStatus            `json:"pipeline_intent,omitempty"`
	ScheduledExecution *handler.PipelineExecutionResponse       `json:"scheduled_execution,omitempty"`
	ProjectID          string                                   `json:"project_id"`
	Quota              *pipelinequota.Snapshot                  `json:"quota,omitempty"`
	FullQuota          *pipelinequota.Snapshot                  `json:"full_quota,omitempty"`
	ScheduledPipeline  *scopedfirestore.ScheduledPipelineStatus `json:"scheduled_pipeline,omitempty"`
	SuggestedQueries   []string                                 `json:"suggested_queries"`
}

type adminPipelineTriggerRequest struct {
	CleanRebuild bool   `json:"clean_rebuild"`
	Stage        string `json:"stage"`
}

type adminPipelineTriggerResponse struct {
	Status       string `json:"status"`
	ExecutionID  string `json:"execution_id"`
	CleanRebuild bool   `json:"clean_rebuild"`
	Stage        string `json:"stage"`
}

type adminPipelineStatusResponse struct {
	ProjectID     string                             `json:"project_id"`
	LastExecution *handler.PipelineExecutionResponse `json:"last_execution"`
}

type cloudRunExecutionsResponse struct {
	Executions    []cloudRunExecution `json:"executions"`
	NextPageToken string              `json:"nextPageToken"`
}

type cloudRunExecution struct {
	Name             string                    `json:"name"`
	StartTime        string                    `json:"startTime"`
	CompletionTime   string                    `json:"completionTime"`
	EndTime          string                    `json:"endTime"`
	CompletionStatus string                    `json:"completionStatus"`
	Conditions       []cloudRunCondition       `json:"conditions"`
	RunningCount     int                       `json:"runningCount"`
	SucceededCount   int                       `json:"succeededCount"`
	FailedCount      int                       `json:"failedCount"`
	CancelledCount   int                       `json:"cancelledCount"`
	Template         cloudRunExecutionTemplate `json:"template"`
}

type cloudRunExecutionTemplate struct {
	Containers []cloudRunContainer `json:"containers"`
}

type cloudRunContainer struct {
	Env []cloudRunEnv `json:"env"`
}

type cloudRunEnv struct {
	Name  string `json:"name"`
	Value string `json:"value"`
}

type cloudRunCondition struct {
	Type   string `json:"type"`
	State  string `json:"state"`
	Status string `json:"status"`
	Reason string `json:"reason"`
}

// PipelineStatus handles GET /api/v1/pipeline/status.
//
//	@Summary		Pipeline execution status
//	@Description	Returns the latest Cloud Run pipeline execution for the current project, including a bounded typed failure diagnostic when available. Pass execution_id to fetch a specific execution. When an execution is available, last_execution.log_url points to the authenticated log endpoint.
//	@Tags			pipeline
//	@Produce		json
//	@Param			execution_id	query		string	false	"Cloud Run execution ID"
//	@Success		200				{object}	pipelineStatusResponse
//	@Failure		400				{object}	handler.ErrorResponse
//	@Failure		401				{object}	handler.ErrorResponse
//	@Failure		500				{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Security		ProjectHeader
//	@Router			/api/v1/pipeline/status [get]
func (h *Handler) PipelineStatus(c *gin.Context) {
	userID := strings.TrimSpace(c.GetString("userID"))
	if userID == "" {
		c.JSON(http.StatusUnauthorized, handler.ErrorResponse{Error: "user not authenticated"})
		return
	}
	projectID := strings.TrimSpace(c.GetString("projectID"))
	if projectID == "" {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "project is required"})
		return
	}

	ctx, root := observability.StartPipelineSpan(c.Request.Context(), "pipeline.status")
	c.Request = c.Request.WithContext(ctx)
	rootOutcome := "failure"
	defer func() { observability.FinishPipelineSpan(root, rootOutcome) }()
	executionID := strings.TrimSpace(c.Query("execution_id"))
	if executionID != "" {
		var err error
		executionID, err = validatePipelineExecutionID(executionID)
		if err != nil {
			c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: err.Error()})
			return
		}
	}
	response := pipelineStatusResponse{ProjectID: projectID}
	intentID := strings.TrimSpace(c.Query("intent_id"))
	if intentID != "" && !auth.ValidPathSegment(intentID) {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "invalid Pipeline intent ID"})
		return
	}
	if intentStore, ok := h.effectiveQuotaStore().(pipelineIntentQuotaStore); ok {
		intent, exists, intentErr := intentStore.GetPipelineIntent(ctx, userID, projectID, intentID)
		if intentErr != nil {
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: pipelineStatusUnavailableMessage})
			return
		}
		if intentID != "" && !exists {
			c.JSON(http.StatusNotFound, handler.ErrorResponse{Error: "Pipeline intent not found"})
			return
		}
		if exists {
			response.PipelineIntent = pipelineIntentStatusDTO(intent)
		}
	}
	skipExecutionLookup := false
	if response.PipelineIntent != nil && executionID == "" {
		if response.PipelineIntent.ExecutionID != "" {
			executionID = response.PipelineIntent.ExecutionID
		} else {
			skipExecutionLookup = true
		}
	}
	var suggestedErr error
	response.SuggestedQueries, suggestedErr = h.loadSuggestedQueries(ctx, c)
	if suggestedErr != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: pipelineStatusUnavailableMessage})
		return
	}
	var lastExecution *handler.PipelineExecutionResponse
	if !skipExecutionLookup {
		lookupCtx, lookupSpan := observability.StartPipelineSpan(ctx, "pipeline.status.lookup")
		var lookupErr error
		lastExecution, lookupErr = h.pipelineExecutionStatusForOwner(lookupCtx, executionID, userID, projectID)
		observability.FinishPipelineSpan(lookupSpan, pipelineTraceOutcome(lookupErr))
		if lookupErr != nil {
			if errors.Is(lookupErr, errPipelineExecutionNotFound) {
				c.JSON(http.StatusNotFound, handler.ErrorResponse{Error: errPipelineExecutionNotFound.Error()})
				return
			}
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: pipelineStatusUnavailableMessage})
			return
		}
	}
	response.LastExecution = lastExecution

	// The original quota remains incremental for existing callers; full mode has
	// its own read-only snapshot because it does not require pending raw changes.
	snap, _, err := h.evaluateQuota(ctx, userID, projectID, "")
	if err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: pipelineStatusUnavailableMessage})
		return
	}
	response.Quota = &snap
	response.ScheduledPipeline = h.scheduledPipelineStatus(ctx, userID, projectID, time.Now().UTC())
	response.ScheduledExecution = h.scheduledPipelineExecutionStatus(ctx, userID, projectID, response.ScheduledPipeline)
	if h.localPipeline == nil {
		fullSnap, _, err := h.evaluateQuotaForMode(ctx, userID, projectID, "", pipelinequota.ModeFull)
		if err != nil {
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: pipelineStatusUnavailableMessage})
			return
		}
		response.FullQuota = &fullSnap
	}
	c.JSON(http.StatusOK, response)
	rootOutcome = "success"
}

// RebuildIndex handles POST /api/v1/pipeline/rebuild-index.
func (h *Handler) RebuildIndex(c *gin.Context) {
	userID := strings.TrimSpace(c.GetString("userID"))
	projectID := strings.TrimSpace(c.GetString("projectID"))
	if userID == "" {
		c.JSON(http.StatusUnauthorized, handler.ErrorResponse{Error: "user not authenticated"})
		return
	}
	if projectID == "" {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "project is required"})
		return
	}
	if h.store != nil {
		projectStore := h.store.Scope(userID, projectID)
		if guarded, ok := projectStore.(store.GenerationAware); ok {
			exists, err := guarded.HasCurrentManifest(c.Request.Context())
			if err != nil {
				c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "generated output unavailable"})
				return
			}
			if exists {
				c.JSON(http.StatusConflict, handler.ErrorResponse{Error: "generated output is managed by the pipeline; run the pipeline"})
				return
			}
		}
	}

	ctx := c.Request.Context()
	if h.rebuildIndex != nil {
		next, err := h.rebuildIndex(ctx, userID, projectID)
		if err != nil {
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: generatedDataUnavailableMessage})
			return
		}
		h.invalidateCachesAfterRebuild(userID, projectID)
		c.JSON(http.StatusOK, gin.H{
			"status": "ok",
			"entries": gin.H{
				"concept": len(next.Concept),
				"source":  len(next.Source),
			},
		})
		return
	}
	if h.store == nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "wiki storage is not configured"})
		return
	}
	if h.firestore == nil || h.firestore.Raw() == nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "Firestore client is not configured"})
		return
	}

	fs := h.firestore.Raw()
	if err := acquireRebuildIndexLock(ctx, fs, userID, projectID, time.Now()); err != nil {
		if errors.Is(err, errRebuildIndexLocked) {
			c.JSON(http.StatusConflict, handler.ErrorResponse{Error: "rebuild index already running"})
			return
		}
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: generatedDataUnavailableMessage})
		return
	}
	wikiStore := h.store.Scope(userID, projectID)
	var releaseLegacy func() error
	if session, ok := wikiStore.(store.LegacyGenerationWriteSession); ok {
		locked, release, err := session.BeginLegacyGenerationWrite(ctx)
		if err != nil {
			cleanupErr := finishRebuild(nil, func() error { return releaseRebuildIndexLock(context.Background(), fs, userID, projectID) })
			if cleanupErr != nil || errors.Is(err, store.ErrLeaseCleanup) {
				c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: generatedDataUnavailableMessage})
				return
			}
			if errors.Is(err, store.ErrGenerationManaged) {
				c.JSON(http.StatusConflict, handler.ErrorResponse{Error: "generated output is managed by the pipeline; run the pipeline"})
			} else {
				c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: generatedDataUnavailableMessage})
			}
			return
		}
		releaseLegacy = func() error { return release(context.Background()) }
		wikiStore = locked
	}
	next, err := wikiindex.Rebuild(ctx, newWikiIndexStore(wikiStore))
	if err = finishRebuild(err, releaseLegacy, func() error { return releaseRebuildIndexLock(context.Background(), fs, userID, projectID) }); err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: generatedDataUnavailableMessage})
		return
	}

	h.invalidateCachesAfterRebuild(userID, projectID)
	c.JSON(http.StatusOK, gin.H{
		"status": "ok",
		"entries": gin.H{
			"concept": len(next.Concept),
			"source":  len(next.Source),
		},
	})
}

func (h *Handler) getMetadataAccessToken(ctx context.Context) (string, error) {
	tokenURL := h.metadataTokenURL
	if tokenURL == "" {
		tokenURL = defaultMetadataTokenURL
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, tokenURL, nil)
	if err != nil {
		return "", err
	}
	req.Header.Set("Metadata-Flavor", "Google")

	resp, err := h.pipelineHTTPClient().Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		return "", err
	}
	if resp.StatusCode < http.StatusOK || resp.StatusCode >= http.StatusMultipleChoices {
		return "", fmt.Errorf("metadata token request failed: %s", string(body))
	}

	var tokenResponse struct {
		AccessToken string `json:"access_token"`
	}
	if err := json.Unmarshal(body, &tokenResponse); err != nil {
		return "", err
	}
	if tokenResponse.AccessToken == "" {
		return "", fmt.Errorf("metadata token response missing access_token")
	}
	return tokenResponse.AccessToken, nil
}

func (h *Handler) pipelineHTTPClient() *http.Client {
	if h.httpClient != nil {
		return h.httpClient
	}
	return &http.Client{Timeout: 30 * time.Second}
}

func (h *Handler) cloudRunExecutionsURL() string {
	return h.cloudRunExecutionsURLWithPageToken("")
}

func (h *Handler) cloudRunExecutionsURLWithPageToken(pageToken string) string {
	runURL := h.pipelineJobURL()
	baseURL := strings.TrimSuffix(runURL, ":run")
	values := url.Values{}
	values.Set("pageSize", "20")
	if pageToken != "" {
		values.Set("pageToken", pageToken)
	}
	return baseURL + "/executions?" + values.Encode()
}

func (h *Handler) cloudRunExecutionURL(executionID string) string {
	runURL := h.pipelineJobURL()
	baseURL := strings.TrimSuffix(runURL, ":run")
	return baseURL + "/executions/" + url.PathEscape(executionID)
}

func (h *Handler) pipelineJobURL() string {
	if h.cloudRunJobURL != "" {
		return h.cloudRunJobURL
	}
	return defaultCloudRunJobURL
}

func cloudRunExecutionIDFromRunResponse(body []byte) (string, error) {
	var runResponse cloudRunJobRunResponse
	if err := json.Unmarshal(body, &runResponse); err != nil {
		return "", err
	}
	if executionID := shortCloudRunExecutionName(runResponse.Metadata.Execution, true); executionID != "" {
		return executionID, nil
	}
	if executionID := shortCloudRunExecutionName(runResponse.Metadata.Name, false); executionID != "" {
		return executionID, nil
	}
	if executionID := shortCloudRunExecutionName(runResponse.Response.Name, false); executionID != "" {
		return executionID, nil
	}
	if executionID := shortCloudRunExecutionName(runResponse.Name, false); executionID != "" {
		return executionID, nil
	}
	return "", fmt.Errorf("Cloud Run response missing execution name")
}

func shortCloudRunExecutionName(name string, allowBare bool) string {
	name = strings.TrimSpace(name)
	if name == "" {
		return ""
	}
	const marker = "/executions/"
	if index := strings.LastIndex(name, marker); index >= 0 {
		executionID := name[index+len(marker):]
		if slash := strings.IndexByte(executionID, '/'); slash >= 0 {
			executionID = executionID[:slash]
		}
		return strings.TrimSpace(executionID)
	}
	if allowBare && !strings.Contains(name, "/") {
		return name
	}
	return ""
}

func (h *Handler) pipelineExecutionStatus(ctx context.Context, executionID string) (*handler.PipelineExecutionResponse, error) {
	return h.pipelineExecutionStatusWithOwner(ctx, executionID, nil)
}

func (h *Handler) pipelineExecutionStatusForOwner(ctx context.Context, executionID, userID, projectID string) (*handler.PipelineExecutionResponse, error) {
	response, _, err := h.pipelineExecutionStatusForOwnerWithIdentity(ctx, executionID, userID, projectID)
	return response, err
}

func (h *Handler) pipelineExecutionStatusForOwnerWithIdentity(ctx context.Context, executionID, userID, projectID string) (*handler.PipelineExecutionResponse, string, error) {
	response, reservationID, _, err := h.pipelineExecutionStatusForOwnerWithIncarnation(ctx, executionID, userID, projectID)
	return response, reservationID, err
}

func (h *Handler) pipelineExecutionStatusForOwnerWithIncarnation(ctx context.Context, executionID, userID, projectID string) (*handler.PipelineExecutionResponse, string, string, error) {
	return h.pipelineExecutionStatusWithOwnerAndIncarnation(ctx, executionID, &pipelineExecutionOwner{
		userID:    userID,
		projectID: projectID,
	})
}

type pipelineExecutionOwner struct {
	userID    string
	projectID string
}

func (h *Handler) pipelineExecutionStatusWithOwner(ctx context.Context, executionID string, owner *pipelineExecutionOwner) (*handler.PipelineExecutionResponse, error) {
	response, _, err := h.pipelineExecutionStatusWithOwnerAndIdentity(ctx, executionID, owner)
	return response, err
}

// pipelineExecutionStatusWithOwnerAndIdentity returns the reservation ID from
// the exact Cloud Run execution detail used to construct the response. Keep
// this identity internal to source discovery; it is not part of API JSON.
func (h *Handler) pipelineExecutionStatusWithOwnerAndIdentity(ctx context.Context, executionID string, owner *pipelineExecutionOwner) (*handler.PipelineExecutionResponse, string, error) {
	response, reservationID, _, err := h.pipelineExecutionStatusWithOwnerAndIncarnation(ctx, executionID, owner)
	return response, reservationID, err
}

func (h *Handler) pipelineExecutionStatusWithOwnerAndIncarnation(ctx context.Context, executionID string, owner *pipelineExecutionOwner) (*handler.PipelineExecutionResponse, string, string, error) {
	if h.localPipeline != nil && owner != nil {
		if executor, ok := h.localPipeline.(interface {
			StatusWithIncarnation(context.Context, string, string, string) (*handler.PipelineExecutionResponse, string, string, error)
		}); ok {
			return executor.StatusWithIncarnation(ctx, owner.userID, owner.projectID, executionID)
		}
		response, err := h.localPipeline.Status(ctx, owner.userID, owner.projectID, executionID)
		return response, "", "", err
	}
	token, err := h.getMetadataAccessToken(ctx)
	if err != nil {
		return nil, "", "", err
	}

	if executionID != "" {
		execution, err := h.fetchCloudRunExecution(ctx, token, executionID)
		if err != nil {
			return nil, "", "", err
		}
		if shortCloudRunExecutionName(execution.Name, true) != executionID {
			return nil, "", "", errPipelineExecutionNotFound
		}
		if owner != nil && !cloudRunExecutionOwnedBy(execution, owner.userID, owner.projectID) {
			return nil, "", "", errPipelineExecutionNotFound
		}
		response := newPipelineExecutionResponse(execution)
		reservationID := ""
		attemptID := ""
		if owner != nil {
			reservationID = cloudRunExecutionReservationID(execution, owner.userID, owner.projectID)
			attemptID = cloudRunExecutionAttemptID(execution, owner.userID, owner.projectID)
			h.attachPipelineDiagnostic(ctx, response, owner)
			h.attachPipelineQuotaSettlement(ctx, response, owner, reservationID, attemptID)
			h.attachPipelineExecutionEvidence(ctx, response, owner, executionID)
		}
		return response, reservationID, attemptID, nil
	}

	pageToken := ""
	for {
		executions, err := h.listCloudRunExecutions(ctx, token, pageToken)
		if err != nil {
			return nil, "", "", err
		}
		if owner == nil {
			if len(executions.Executions) == 0 {
				return nil, "", "", nil
			}
			return newPipelineExecutionResponse(executions.Executions[0]), "", "", nil
		}
		for _, execution := range executions.Executions {
			if cloudRunExecutionOwnedBy(execution, owner.userID, owner.projectID) {
				response := newPipelineExecutionResponse(execution)
				executionID := shortCloudRunExecutionName(execution.Name, true)
				h.attachPipelineDiagnostic(ctx, response, owner)
				reservationID := cloudRunExecutionReservationID(execution, owner.userID, owner.projectID)
				attemptID := cloudRunExecutionAttemptID(execution, owner.userID, owner.projectID)
				h.attachPipelineQuotaSettlement(ctx, response, owner, reservationID, attemptID)
				h.attachPipelineExecutionEvidence(ctx, response, owner, executionID)
				return response, reservationID, attemptID, nil
			}
		}
		if executions.NextPageToken == "" {
			return nil, "", "", nil
		}
		pageToken = executions.NextPageToken
	}
}

type pipelinePublicationReceiptReader interface {
	ReadLocalPublicationReceipt(context.Context, string) ([]byte, error)
}

type pipelineCurrentManifestReader interface {
	CurrentManifest(context.Context) (generation.Manifest, int64, bool, error)
}

type pipelinePublicationOutcome int

const (
	pipelinePublicationUnknown pipelinePublicationOutcome = iota
	pipelinePublicationAbsent
	pipelinePublicationCommitted
)

func (h *Handler) cloudRunPublicationOutcome(ctx context.Context, owner *pipelineExecutionOwner, executionID string) (outcome pipelinePublicationOutcome) {
	return h.cloudRunPublicationOutcomeWithSpan(ctx, owner, executionID, "pipeline.status.publication")
}

func (h *Handler) cloudRunQuotaPublicationOutcome(ctx context.Context, owner *pipelineExecutionOwner, executionID string) pipelinePublicationOutcome {
	return h.cloudRunPublicationOutcomeWithSpan(ctx, owner, executionID, "pipeline.quota.publication")
}

func (h *Handler) cloudRunPublicationOutcomeWithSpan(ctx context.Context, owner *pipelineExecutionOwner, executionID, spanName string) (outcome pipelinePublicationOutcome) {
	ctx, span := observability.StartPipelineSpan(ctx, spanName)
	defer func() {
		label := "unknown"
		if outcome == pipelinePublicationCommitted {
			label = "committed"
		} else if outcome == pipelinePublicationAbsent {
			label = "not_committed"
		}
		observability.FinishPipelineSpan(span, label)
	}()
	if h.store == nil || owner == nil || executionID == "" {
		return pipelinePublicationUnknown
	}
	project := h.store.Scope(owner.userID, owner.projectID)
	reader, ok := project.(pipelinePublicationReceiptReader)
	if !ok {
		return pipelinePublicationUnknown
	}
	data, err := reader.ReadLocalPublicationReceipt(ctx, executionID)
	if err == nil {
		receipt, decodeErr := localcloud.DecodePublicationReceipt(data)
		if decodeErr != nil || receipt.ExecutionID != executionID {
			return pipelinePublicationUnknown
		}
		return pipelinePublicationCommitted
	}
	if !errors.Is(err, store.ErrObjectNotExist) && !errors.Is(err, storage.ErrObjectNotExist) {
		return pipelinePublicationUnknown
	}
	manifestReader, ok := project.(pipelineCurrentManifestReader)
	if !ok {
		return pipelinePublicationUnknown
	}
	manifest, _, exists, manifestErr := manifestReader.CurrentManifest(ctx)
	if manifestErr != nil {
		return pipelinePublicationUnknown
	}
	if exists && manifest.LocalExecutionID == executionID {
		return pipelinePublicationCommitted
	}
	diagnostic, diagnosticExecution, diagnosticErr := readPipelineFailureDiagnosticWithExecution(ctx, project, executionID)
	if diagnosticErr != nil || diagnosticExecution != executionID {
		return pipelinePublicationUnknown
	}
	switch pipelinediagnostic.PublicationOutcomeForStage(pipelinediagnostic.Stage(diagnostic.Stage)) {
	case pipelinediagnostic.PublicationOutcomeAbsent:
		return pipelinePublicationAbsent
	case pipelinediagnostic.PublicationOutcomeCommitted:
		return pipelinePublicationCommitted
	default:
		return pipelinePublicationUnknown
	}
}

func (h *Handler) cloudRunStatusWithPublicationEvidence(ctx context.Context, owner *pipelineExecutionOwner, executionID string) string {
	switch h.cloudRunPublicationOutcome(ctx, owner, executionID) {
	case pipelinePublicationCommitted:
		return "SUCCEEDED"
	case pipelinePublicationAbsent:
		return "FAILED"
	default:
		// Cloud Run's terminal child result is known independently of whether
		// GCS publication evidence is currently readable; quota stays pending.
		return "FAILED"
	}
}

func (h *Handler) attachPipelineExecutionEvidence(ctx context.Context, response *handler.PipelineExecutionResponse, owner *pipelineExecutionOwner, executionID string) {
	if response == nil || owner == nil || response.CompileMode != string(pipelinequota.ModeFull) {
		return
	}
	h.attachExactPipelineExecutionEvidence(ctx, response, owner, executionID)
}

func (h *Handler) attachExactPipelineExecutionEvidence(ctx context.Context, response *handler.PipelineExecutionResponse, owner *pipelineExecutionOwner, executionID string) {
	if response == nil || owner == nil || executionID == "" {
		return
	}
	response.PublicationOutcome = "unknown"
	switch h.cloudRunPublicationOutcome(ctx, owner, executionID) {
	case pipelinePublicationCommitted:
		response.PublicationOutcome = "confirmed_published"
	case pipelinePublicationAbsent:
		response.PublicationOutcome = "confirmed_not_published"
	}
	response.ConsumedGuidance = h.readConsumedGuidanceEvidence(ctx, owner, executionID)
}

func (h *Handler) readConsumedGuidanceEvidence(ctx context.Context, owner *pipelineExecutionOwner, executionID string) *handler.PipelineConsumedGuidanceEvidence {
	evidence := &handler.PipelineConsumedGuidanceEvidence{Status: "unavailable", Revision: nil}
	if h.firestore == nil || h.firestore.Raw() == nil || owner == nil || executionID == "" {
		return evidence
	}
	stateRef := scopedfirestore.Collection(h.firestore.Raw(), "projects").
		Doc(projectDocID(owner.userID, owner.projectID)).Collection("profile").Doc("state")
	documents, err := stateRef.Collection(profileruntime.CompileReceiptsCollection).
		Where("execution_id", "==", executionID).Limit(2).Documents(ctx).GetAll()
	if err != nil || len(documents) != 1 {
		return evidence
	}
	var receipt profileruntime.CompileReceipt
	if documents[0].DataTo(&receipt) != nil || receipt.UserID != owner.userID || receipt.ProjectID != owner.projectID ||
		receipt.ExecutionID != executionID || receipt.ContentGeneration != documents[0].Ref.ID || receipt.ManifestGeneration <= 0 ||
		!isLowerProfileDigest(receipt.ManifestSHA256) || !isLowerProfileDigest(receipt.CanonicalConceptsDigest) {
		return evidence
	}
	if _, err := generation.ArchivedManifestPath(receipt.ContentGeneration); err != nil {
		return evidence
	}
	evidence.ExecutionID = executionID
	evidence.ContentGeneration = receipt.ContentGeneration
	evidence.SavedProfileRevision = receipt.ProfileRevision
	evidence.SavedProfileInputDigest = receipt.RequirementsDigest
	evidence.SourceProfileRevision = receipt.ConsumedGuidanceSourceRevision
	evidence.SourceContentGeneration = receipt.ConsumedGuidanceSourceContentGeneration
	evidence.SourceCandidateID = receipt.ConsumedGuidanceSourceCandidateID
	evidence.SourceProfileInputDigest = receipt.ConsumedGuidanceInputDigest
	evidence.SourceModelVersion = receipt.ConsumedGuidanceModelVersion
	evidence.SourcePromptVersion = receipt.ConsumedGuidancePromptVersion
	evidence.SourceSchemaVersion = receipt.ConsumedGuidanceSchemaVersion
	evidence.SourceStatus = receipt.ConsumedGuidanceStatus
	switch receipt.ConsumedGuidanceKind {
	case "none":
		if receipt.ConsumedGuidanceRevision != nil || receipt.ConsumedBootstrapGuidance != nil || receipt.ConsumedActiveGuidance != nil {
			return &handler.PipelineConsumedGuidanceEvidence{Status: "unavailable", Revision: nil}
		}
		evidence.Status, evidence.Kind = "available", "none"
	case "active":
		if receipt.ConsumedGuidanceRevision == nil || !isLowerProfileDigest(*receipt.ConsumedGuidanceRevision) || receipt.ConsumedBootstrapGuidance != nil ||
			(receipt.ConsumedActiveGuidance != nil && (receipt.ConsumedActiveGuidance.Revision != *receipt.ConsumedGuidanceRevision ||
				receipt.ConsumedActiveGuidance.InputDigest != receipt.ConsumedGuidanceInputDigest ||
				receipt.ConsumedActiveGuidance.ModelVersion != receipt.ConsumedGuidanceModelVersion ||
				receipt.ConsumedActiveGuidance.PromptVersion != receipt.ConsumedGuidancePromptVersion ||
				receipt.ConsumedActiveGuidance.SchemaVersion != receipt.ConsumedGuidanceSchemaVersion)) {
			return &handler.PipelineConsumedGuidanceEvidence{Status: "unavailable", Revision: nil}
		}
		revision := *receipt.ConsumedGuidanceRevision
		evidence.Status, evidence.Kind, evidence.Revision = "available", "active", &revision
	case "bootstrap":
		if receipt.ConsumedGuidanceRevision == nil || !isLowerProfileDigest(*receipt.ConsumedGuidanceRevision) || receipt.ConsumedBootstrapGuidance == nil ||
			receipt.ConsumedBootstrapGuidance.Revision != *receipt.ConsumedGuidanceRevision || receipt.ConsumedActiveGuidance != nil {
			return &handler.PipelineConsumedGuidanceEvidence{Status: "unavailable", Revision: nil}
		}
		revision := *receipt.ConsumedGuidanceRevision
		evidence.Status, evidence.Kind, evidence.Revision = "available", "bootstrap", &revision
	default:
		return &handler.PipelineConsumedGuidanceEvidence{Status: "unavailable", Revision: nil}
	}
	return evidence
}

func (h *Handler) writeConfirmedPipelineInvokeFailure(ctx context.Context, userID, projectID, reservationID, attemptID string) error {
	if h.store == nil || userID == "" || projectID == "" || reservationID == "" {
		return errors.New("pipeline recovery storage unavailable")
	}
	evidence := pipelinediagnostic.ConfirmedInvokeFailure{
		Version: 1, Status: "failed", AttemptID: strings.TrimSpace(attemptID), Stage: pipelinediagnostic.StageUnknown,
		ErrorClass: pipelinediagnostic.ErrorClassUnknown, Execution: reservationID,
		Message: pipelinediagnostic.ConfirmedInvokeFailureMessage,
	}
	data, err := json.Marshal(evidence)
	if err != nil {
		return err
	}
	_, err = h.store.Scope(userID, projectID).WriteBytes(ctx, data, pipelinediagnostic.ConfirmedInvokeFailureObjectPath(reservationID, attemptID))
	return err
}

func (h *Handler) hasConfirmedPipelineInvokeFailure(ctx context.Context, reservation scopedfirestore.QuotaReservation) (bool, error) {
	if h.store == nil || reservation.UserID == "" || reservation.ProjectID == "" || reservation.ID == "" {
		return false, nil
	}
	reader, ok := h.store.Scope(reservation.UserID, reservation.ProjectID).(limitedPipelineLogReader)
	if !ok {
		return false, nil
	}
	data, err := reader.ReadFileLimited(ctx, pipelinediagnostic.ConfirmedInvokeFailureObjectPath(reservation.ID, reservation.AttemptID), maxPipelineDiagnosticBytes+1)
	if errors.Is(err, store.ErrObjectNotExist) || errors.Is(err, storage.ErrObjectNotExist) {
		legacyScheduled := reservation.Trigger == pipelinequota.TriggerScheduledDaily && reservation.IntentStatus == "" &&
			reservation.AttemptID != "" && reservation.AttemptID != reservation.ID
		if !legacyScheduled {
			return false, nil
		}
		data, err = reader.ReadFileLimited(ctx, "cache/pipeline-"+reservation.ID+".failure.json", maxPipelineDiagnosticBytes+1)
		if errors.Is(err, store.ErrObjectNotExist) || errors.Is(err, storage.ErrObjectNotExist) {
			return false, nil
		}
	}
	if err != nil {
		return false, err
	}
	if len(data) > maxPipelineDiagnosticBytes {
		return false, nil
	}
	evidence, err := pipelinediagnostic.DecodeConfirmedInvokeFailure(data)
	if err != nil {
		return false, nil
	}
	return evidence.Confirms(reservation.ID, reservation.AttemptID, reservation.Trigger == pipelinequota.TriggerScheduledDaily), nil
}

func (h *Handler) attachPipelineDiagnostic(ctx context.Context, response *handler.PipelineExecutionResponse, owner *pipelineExecutionOwner) {
	if response == nil || owner == nil {
		return
	}
	switch response.Status {
	case "RUNNING", "UNKNOWN":
		response.LogState = pipelineLogStatePending
		return
	case "SUCCEEDED", "CANCELLED", "FAILED":
		// Raw log availability is independent from the typed diagnostic.
	default:
		response.LogState = pipelineLogStateUnavailable
		response.LogStateReason = "unsupported_execution_status"
		return
	}
	if response.Status == "FAILED" {
		response.DiagnosticState = "unavailable"
	}

	projectStore := h.store
	if projectStore == nil {
		response.LogState = pipelineLogStateUnavailable
		response.LogStateReason = "storage_unavailable"
		return
	}
	project := projectStore.Scope(owner.userID, owner.projectID)
	stat, ok := project.(pipelineLogStatter)
	if !ok {
		response.LogState = pipelineLogStateUnavailable
		response.LogStateReason = "storage_unavailable"
	} else {
		executionID := shortCloudRunExecutionName(response.Name, true)
		size, err := stat.StatFile(ctx, "cache/pipeline-"+executionID+".log")
		switch {
		case errors.Is(err, store.ErrObjectNotExist), errors.Is(err, storage.ErrObjectNotExist):
			response.LogState = pipelineLogStateUnavailable
			response.LogStateReason = "log_unavailable"
		case err != nil:
			response.LogState = pipelineLogStateUnavailable
			response.LogStateReason = "storage_unavailable"
		case size < 0 || size > pipelinediagnostic.MaxPipelineLogBytes:
			response.LogState = pipelineLogStateUnavailable
			response.LogStateReason = "log_too_large"
		default:
			response.LogState = pipelineLogStateAvailable
		}
	}
	if response.Status == "FAILED" {
		if diagnostic, err := readPipelineFailureDiagnostic(ctx, project, response.Name); err == nil {
			response.Diagnostic = diagnostic
			response.DiagnosticState = "available"
			response.FailureReason = diagnostic.Message
			if response.FailureReason == "" {
				response.FailureReason = diagnostic.DetailCode
			}
		}
	}
}

func (h *Handler) attachPipelineQuotaSettlement(ctx context.Context, response *handler.PipelineExecutionResponse, owner *pipelineExecutionOwner, reservationID, attemptID string) {
	ctx, span := observability.StartPipelineSpan(ctx, "pipeline.status.settlement")
	outcome := "unknown"
	defer func() { observability.FinishPipelineSpan(span, outcome) }()
	response.QuotaSettlement = "not_applicable"
	if reservationID == "" {
		outcome = "not_applicable"
		return
	}
	if h.firestore == nil {
		response.QuotaSettlement = "unknown"
		return
	}
	reservation, exists, _, err := scopedfirestore.GetQuotaReservationForAttemptSnapshotFromFirestore(ctx, h.firestore.Raw(), reservationID, attemptID, owner.userID, owner.projectID)
	if err != nil || !exists {
		response.QuotaSettlement = "unknown"
		return
	}
	response.QuotaSettlement = reservation.SettlementStatus
	outcome = "success"
}

// pipelineLogStatter is intentionally optional so the main storage contract
// remains stable. Implementations must return metadata only; status polling
// must never fetch the raw log body.
type pipelineLogStatter interface {
	StatFile(context.Context, string) (int64, error)
}

type limitedPipelineLogReader interface {
	ReadFileLimited(context.Context, string, int64) ([]byte, error)
}

func readPipelineLog(ctx context.Context, projectStore store.Store, executionName string) ([]byte, error) {
	executionID := shortCloudRunExecutionName(executionName, true)
	if executionID == "" {
		return nil, errors.New("invalid execution name")
	}
	reader, ok := projectStore.(limitedPipelineLogReader)
	if !ok {
		return nil, errors.New("bounded pipeline log reader unavailable")
	}
	data, err := reader.ReadFileLimited(ctx, "cache/pipeline-"+executionID+".log", pipelinediagnostic.MaxPipelineLogBytes+1)
	if err != nil {
		return nil, err
	}
	if len(data) > pipelinediagnostic.MaxPipelineLogBytes {
		return nil, errors.New("pipeline log exceeds worker contract")
	}
	return []byte(strings.ToValidUTF8(string(data), "?")), nil
}

func readPipelineFailureDiagnostic(ctx context.Context, projectStore store.Store, executionName string) (*handler.PipelineFailureDiagnostic, error) {
	executionID := shortCloudRunExecutionName(executionName, true)
	if executionID == "" {
		return nil, errors.New("invalid execution name")
	}
	diagnostic, _, err := readPipelineFailureDiagnosticWithExecution(ctx, projectStore, executionID)
	return diagnostic, err
}

func readPipelineFailureDiagnosticWithExecution(ctx context.Context, projectStore store.Store, executionID string) (*handler.PipelineFailureDiagnostic, string, error) {
	reader, ok := projectStore.(limitedPipelineLogReader)
	if !ok {
		return nil, "", errors.New("bounded pipeline diagnostic reader unavailable")
	}
	data, err := reader.ReadFileLimited(ctx, "cache/pipeline-"+executionID+".failure.json", maxPipelineDiagnosticBytes+1)
	if err != nil {
		return nil, "", err
	}
	if len(data) > maxPipelineDiagnosticBytes {
		return nil, "", errors.New("diagnostic too large")
	}
	var payload struct {
		Version           int    `json:"version"`
		Status            string `json:"status"`
		Stage             string `json:"stage"`
		ErrorClass        string `json:"error_class"`
		DetailCode        string `json:"detail_code,omitempty"`
		Child             string `json:"child_command,omitempty"`
		ExitCode          *int   `json:"exit_code,omitempty"`
		Execution         string `json:"execution,omitempty"`
		Message           string `json:"message,omitempty"`
		BYOKFailureReason string `json:"byok_failure_reason,omitempty"`
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&payload); err != nil {
		return nil, "", err
	}
	var trailing any
	if err := decoder.Decode(&trailing); err != io.EOF {
		return nil, "", errors.New("diagnostic has trailing data")
	}
	if payload.Version != 1 || payload.Status != "failed" {
		return nil, "", errors.New("unsupported diagnostic")
	}
	if payload.Execution != "" && payload.Execution != executionID {
		return nil, "", errors.New("diagnostic execution mismatch")
	}
	if len(payload.Message) > 512 {
		return nil, "", errors.New("diagnostic message too large")
	}
	if payload.BYOKFailureReason != "" && (!handler.ValidBYOKFailureReason(payload.BYOKFailureReason) || payload.Stage != "synto_run" || payload.Child != "run" || payload.ErrorClass != "child_exit") {
		return nil, "", errors.New("invalid BYOK failure diagnostic")
	}
	if _, ok := pipelinediagnostic.ValidStages[pipelinediagnostic.Stage(payload.Stage)]; !ok {
		return nil, "", errors.New("invalid diagnostic stage")
	}
	if _, ok := pipelinediagnostic.ValidErrorClasses[pipelinediagnostic.ErrorClass(payload.ErrorClass)]; !ok {
		return nil, "", errors.New("invalid diagnostic class")
	}
	if payload.DetailCode != "" {
		if payload.Stage != "concept_reconciliation" {
			return nil, "", errors.New("invalid diagnostic detail")
		}
		if _, ok := pipelinediagnostic.ValidDetailCodes[pipelinediagnostic.DetailCode(payload.DetailCode)]; !ok {
			return nil, "", errors.New("invalid diagnostic detail")
		}
	}
	if payload.Child != "" {
		if _, ok := pipelinediagnostic.ValidChildCommands[pipelinediagnostic.ChildCommand(payload.Child)]; !ok {
			return nil, "", errors.New("invalid diagnostic child")
		}
	} else if payload.ExitCode != nil {
		return nil, "", errors.New("diagnostic exit code without child")
	}
	if payload.ExitCode != nil && (*payload.ExitCode < 0 || *payload.ExitCode > 255) {
		return nil, "", errors.New("invalid diagnostic exit code")
	}
	return &handler.PipelineFailureDiagnostic{
		Version: payload.Version, Status: payload.Status, Stage: payload.Stage,
		ErrorClass: payload.ErrorClass, DetailCode: payload.DetailCode,
		Child: payload.Child, ExitCode: payload.ExitCode, Message: payload.Message,
		BYOKFailureReason: payload.BYOKFailureReason,
	}, payload.Execution, nil
}

func (h *Handler) fetchCloudRunExecution(ctx context.Context, token, executionID string) (cloudRunExecution, error) {
	statusURL := h.cloudRunExecutionURL(executionID)
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, statusURL, nil)
	if err != nil {
		return cloudRunExecution{}, err
	}
	req.Header.Set("Authorization", "Bearer "+token)

	resp, err := h.pipelineHTTPClient().Do(req)
	if err != nil {
		return cloudRunExecution{}, err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		return cloudRunExecution{}, err
	}
	if resp.StatusCode == http.StatusNotFound {
		return cloudRunExecution{}, errPipelineExecutionNotFound
	}
	if resp.StatusCode < http.StatusOK || resp.StatusCode >= http.StatusMultipleChoices {
		return cloudRunExecution{}, fmt.Errorf("%s", string(body))
	}

	var execution cloudRunExecution
	if err := json.Unmarshal(body, &execution); err != nil {
		return cloudRunExecution{}, err
	}
	return execution, nil
}

func (h *Handler) listCloudRunExecutions(ctx context.Context, token, pageToken string) (cloudRunExecutionsResponse, error) {
	statusURL := h.cloudRunExecutionsURLWithPageToken(pageToken)
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, statusURL, nil)
	if err != nil {
		return cloudRunExecutionsResponse{}, err
	}
	req.Header.Set("Authorization", "Bearer "+token)

	resp, err := h.pipelineHTTPClient().Do(req)
	if err != nil {
		return cloudRunExecutionsResponse{}, err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		return cloudRunExecutionsResponse{}, err
	}
	if resp.StatusCode < http.StatusOK || resp.StatusCode >= http.StatusMultipleChoices {
		return cloudRunExecutionsResponse{}, fmt.Errorf("%s", string(body))
	}

	var executions cloudRunExecutionsResponse
	if err := json.Unmarshal(body, &executions); err != nil {
		return cloudRunExecutionsResponse{}, err
	}
	return executions, nil
}

func cloudRunExecutionOwnedBy(execution cloudRunExecution, userID, projectID string) bool {
	userID = strings.TrimSpace(userID)
	projectID = strings.TrimSpace(projectID)
	if userID == "" || projectID == "" {
		return false
	}

	for _, container := range execution.Template.Containers {
		env := make(map[string]string)
		for _, variable := range container.Env {
			env[variable.Name] = variable.Value
		}
		if env["USER_ID"] == userID &&
			env["PROJECT_ID"] == projectID &&
			env["TASK_TYPE"] == "pipeline" {
			return true
		}
	}
	return false
}

func newPipelineExecutionResponse(execution cloudRunExecution) *handler.PipelineExecutionResponse {
	endTime := execution.CompletionTime
	if endTime == "" {
		endTime = execution.EndTime
	}
	return &handler.PipelineExecutionResponse{
		Name:        execution.Name,
		Status:      cloudRunExecutionStatus(execution),
		CompileMode: pipelineExecutionMode(execution),
		StartTime:   execution.StartTime,
		EndTime:     endTime,
		Duration:    executionDuration(execution.StartTime, endTime),
		LogURL:      pipelineLogURLForExecution(execution),
	}
}

func pipelineExecutionMode(execution cloudRunExecution) string {
	for _, container := range execution.Template.Containers {
		for _, env := range container.Env {
			if env.Name == "CLEAN_REBUILD" && strings.EqualFold(strings.TrimSpace(env.Value), "true") {
				return string(pipelinequota.ModeFull)
			}
		}
	}
	return string(pipelinequota.ModeIncremental)
}

func pipelineLogURLForExecution(execution cloudRunExecution) string {
	executionID := shortCloudRunExecutionName(execution.Name, true)
	if executionID == "" {
		return ""
	}
	return "/api/v1/pipeline/log?execution_id=" + url.QueryEscape(executionID)
}

// PipelineLog handles GET /api/v1/pipeline/log.
//
//	@Summary		Read pipeline log
//	@Description	Returns bounded raw pipeline stdout/stderr for the authenticated owning project execution.
//	@Tags			pipeline
//	@Produce		plain
//	@Param			execution_id	query		string	true	"Cloud Run execution ID"
//	@Success		200				{string}	string
//	@Failure		400				{object}	handler.ErrorResponse
//	@Failure		401				{object}	handler.ErrorResponse
//	@Failure		404				{object}	handler.ErrorResponse
//	@Failure		500				{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Security		ProjectHeader
//	@Router			/api/v1/pipeline/log [get]
func (h *Handler) PipelineLog(c *gin.Context) {
	userID := strings.TrimSpace(c.GetString("userID"))
	if userID == "" {
		c.JSON(http.StatusUnauthorized, handler.ErrorResponse{Error: "user not authenticated"})
		return
	}
	projectID := strings.TrimSpace(c.GetString("projectID"))
	if projectID == "" {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "project is required"})
		return
	}

	executionID := strings.TrimSpace(c.Query("execution_id"))
	_, err := pipelineLogPath(executionID)
	if err != nil {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: err.Error()})
		return
	}
	execution, err := h.pipelineExecutionStatusForOwner(c.Request.Context(), executionID, userID, projectID)
	if err != nil {
		if errors.Is(err, errPipelineExecutionNotFound) {
			c.JSON(http.StatusNotFound, handler.ErrorResponse{Error: errPipelineExecutionNotFound.Error()})
			return
		}
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: pipelineExecutionUnavailableMessage})
		return
	}

	wikiStore, err := h.GetStore(c)
	if err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: generatedDataUnavailableMessage})
		return
	}
	data, err := readPipelineLog(c.Request.Context(), wikiStore, execution.Name)
	if err != nil {
		if errors.Is(err, storage.ErrObjectNotExist) {
			c.JSON(http.StatusNotFound, handler.ErrorResponse{Error: "pipeline log not found"})
			return
		}
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: generatedDataUnavailableMessage})
		return
	}
	c.Data(http.StatusOK, "text/plain; charset=utf-8", data)
}

func pipelineLogPath(executionID string) (string, error) {
	var err error
	executionID, err = validatePipelineExecutionID(executionID)
	if err != nil {
		return "", err
	}
	return "cache/pipeline-" + executionID + ".log", nil
}

func validatePipelineExecutionID(executionID string) (string, error) {
	executionID = strings.TrimSpace(executionID)
	if executionID == "" {
		return "", errors.New("execution_id is required")
	}
	if strings.ContainsAny(executionID, `/\`+"\x00") || executionID == "." || executionID == ".." || strings.Contains(executionID, "..") {
		return "", errors.New("invalid execution_id")
	}
	return executionID, nil
}

func cloudRunExecutionStatus(execution cloudRunExecution) string {
	if execution.CompletionStatus != "" {
		return normalizeCloudRunStatus(execution.CompletionStatus)
	}
	for _, condition := range execution.Conditions {
		if condition.Type != "Completed" {
			continue
		}
		if condition.State != "" {
			return normalizeCloudRunStatus(condition.State)
		}
		if condition.Status != "" {
			return normalizeCloudRunStatus(condition.Status)
		}
		if condition.Reason != "" {
			return normalizeCloudRunStatus(condition.Reason)
		}
	}
	if execution.FailedCount > 0 {
		return "FAILED"
	}
	if execution.CancelledCount > 0 {
		return "CANCELLED"
	}
	if execution.RunningCount > 0 {
		return "RUNNING"
	}
	if execution.SucceededCount > 0 {
		return "SUCCEEDED"
	}
	return "UNKNOWN"
}

func normalizeCloudRunStatus(value string) string {
	status := strings.ToUpper(strings.TrimSpace(value))
	status = strings.TrimPrefix(status, "CONDITION_")
	status = strings.TrimPrefix(status, "EXECUTION_")
	switch status {
	case "SUCCEEDED", "TRUE":
		return "SUCCEEDED"
	case "FAILED", "FALSE":
		return "FAILED"
	case "CANCELLED":
		return "CANCELLED"
	case "PENDING", "RECONCILING":
		return "RUNNING"
	case "UNKNOWN":
		return "UNKNOWN"
	default:
		return status
	}
}

func executionDuration(startTime, endTime string) string {
	if startTime == "" || endTime == "" {
		return ""
	}
	start, err := time.Parse(time.RFC3339Nano, startTime)
	if err != nil {
		return ""
	}
	end, err := time.Parse(time.RFC3339Nano, endTime)
	if err != nil {
		return ""
	}
	if end.Before(start) {
		return ""
	}
	return end.Sub(start).String()
}

// Status handles GET /api/v1/status using the request's GCS scope.
//
//	@Summary		Pipeline status
//	@Description	Returns counts and lock status from GCS, search index, and Firestore.
//	@Tags			status
//	@Produce		json
//	@Success		200		{object}	handler.StatusResponse
//	@Failure		500		{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Security		ProjectHeader
//	@Router			/api/v1/status [get]
func (h *Handler) Status(c *gin.Context) {
	userID := strings.TrimSpace(c.GetString("userID"))
	if userID == "" {
		c.JSON(http.StatusUnauthorized, handler.ErrorResponse{Error: "user not authenticated"})
		return
	}
	projectID := strings.TrimSpace(c.GetString("projectID"))
	if projectID == "" {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "project is required"})
		return
	}

	gcsClient, err := h.GetGCSClient(c)
	if err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "generated data unavailable"})
		return
	}

	ctx := c.Request.Context()
	sources, _ := listSourcesCacheFirst(ctx, gcsClient)
	concepts, _ := listConceptsCacheFirst(ctx, gcsClient, true)

	resp := handler.StatusResponse{
		SourcesCount:     len(sources),
		ConceptsCount:    len(concepts),
		RawCount:         rawFileCount(ctx, gcsClient),
		IndexSources:     h.index.SourceCount(),
		IndexConcepts:    h.index.ConceptCount(),
		SuggestedQueries: []string{},
	}

	suggestedQueries, err := h.loadSuggestedQueries(ctx, c)
	if err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "generated data unavailable"})
		return
	}
	resp.SuggestedQueries = suggestedQueries

	if lastExecution, err := h.pipelineExecutionStatusForOwner(ctx, "", userID, projectID); err == nil {
		resp.LastExecution = lastExecution
	}
	if h.effectiveQuotaStore() != nil {
		if quota, _, err := h.evaluateQuota(ctx, userID, projectID, ""); err == nil {
			resp.Quota = &quota
		}
	}
	resp.ScheduledPipeline = h.scheduledPipelineStatus(ctx, userID, projectID, time.Now().UTC())
	resp.ScheduledExecution = h.scheduledPipelineExecutionStatus(ctx, userID, projectID, resp.ScheduledPipeline)

	if h.firestore != nil {
		lock, err := h.firestore.GetStatus(ctx)
		if err == nil {
			resp.Locked = lock.Locked
			resp.LockWorker = lock.Worker
			resp.LockExpiry = lock.LockExpiry.Format(time.RFC3339)
		}
		running, err := h.firestore.CountActiveLocks(ctx)
		if err == nil {
			resp.RunningPipelines = running
		}
	}

	c.JSON(http.StatusOK, resp)
}

func (h *Handler) loadSuggestedQueries(ctx context.Context, c *gin.Context) ([]string, error) {
	wikiStore, err := h.GetStore(c)
	if err != nil {
		if errors.Is(err, errWikiStorageNotConfigured) {
			return []string{}, nil
		}
		return nil, err
	}
	reader, ok := wikiStore.(interface {
		ReadFileLimited(context.Context, string, int64) ([]byte, error)
	})
	if !ok {
		return nil, errors.New("suggested-query bounded reader unavailable")
	}
	// Read one sentinel byte so Decode can distinguish an artifact at the feature
	// bound from one that exceeds it without falling back to an unbounded read.
	data, err := reader.ReadFileLimited(ctx, suggestedqueries.Path, suggestedqueries.MaxArtifactBytes+1)
	if err != nil {
		if errors.Is(err, store.ErrObjectNotExist) || errors.Is(err, storage.ErrObjectNotExist) {
			return []string{}, nil
		} else {
			return nil, err
		}
	} else {
		artifact, err := suggestedqueries.Decode(data)
		if err != nil {
			return []string{}, nil
		}
		if !suggestedqueries.IsPublishable(artifact) {
			return []string{}, nil
		}
		queries := suggestedqueries.Queries(artifact)
		return queries, nil
	}
}

// rawFileCount returns the live number of files under project raw/ (ListRawFiles).
// Intentionally ignores cache/raw_status.json so nav/status counts update after upload
// without waiting for pipeline postprocess (LWC-129). List errors yield 0.
func rawFileCount(ctx context.Context, wikiStore store.Store) int {
	files, err := wikiStore.ListRawFiles(ctx)
	if err != nil {
		return 0
	}
	return len(files)
}

// splitProjectDocID parses a Firestore doc ID in the format "{userID}_{projectID}".
func splitProjectDocID(docID string) (userID, projectID string) {
	if len(docID) < 14 {
		return docID, ""
	}
	lastUnderscore := strings.LastIndex(docID, "_")
	if lastUnderscore < 0 || lastUnderscore == len(docID)-1 {
		return docID, ""
	}
	return docID[:lastUnderscore], docID[lastUnderscore+1:]
}

func validAdminProjectSegments(userID, projectID string) bool {
	return auth.ValidPathSegment(userID) && auth.ValidPathSegment(projectID)
}

func (h *Handler) verifyAdminProjectExists(ctx context.Context, docID string) error {
	if h.projectExists != nil {
		return h.projectExists(ctx, docID)
	}
	if h.firestore == nil || h.firestore.Raw() == nil {
		return errFirestoreNotConfigured
	}
	_, err := scopedfirestore.Collection(h.firestore.Raw(), "projects").Doc(docID).Get(ctx)
	return err
}

func (h *Handler) resolveAdminProjectRecord(ctx context.Context, docID string) (adminProjectRecord, error) {
	if h.adminProjectRecordLoader != nil {
		record, err := h.adminProjectRecordLoader(ctx, docID)
		if err != nil {
			return adminProjectRecord{}, err
		}
		if record.id != docID || !validAdminProjectSegments(record.userID, record.projectID) || record.userID+"_"+record.projectID != docID {
			return adminProjectRecord{}, errInvalidAdminProjectRecord
		}
		return record, nil
	}
	if h.firestore == nil || h.firestore.Raw() == nil {
		return adminProjectRecord{}, errFirestoreNotConfigured
	}
	doc, err := scopedfirestore.Collection(h.firestore.Raw(), "projects").Doc(docID).Get(ctx)
	if err != nil {
		return adminProjectRecord{}, err
	}
	record, ok := adminProjectRecordFromFirestoreDoc(docID, doc.Data())
	if !ok {
		return adminProjectRecord{}, errInvalidAdminProjectRecord
	}
	return record, nil
}

type adminProjectEntry struct {
	ID           string `json:"id"`
	Name         string `json:"name"`
	UserID       string `json:"user_id"`
	UserName     string `json:"user_name"`
	UserEmail    string `json:"user_email"`
	ProjectID    string `json:"project_id"`
	ConceptCount int    `json:"concept_count"`
	SourceCount  int    `json:"source_count"`
}

type adminUserEntry struct {
	Status       string                               `json:"status"`
	ID           string                               `json:"id"`
	Name         string                               `json:"name"`
	Email        string                               `json:"email"`
	Role         string                               `json:"role,omitempty"`
	ScopeStates  map[string]auth.ManagementScopeState `json:"scope_states,omitempty"`
	ProjectCount int                                  `json:"project_count"`
}

type adminProjectRecord struct {
	id        string
	name      string
	userID    string
	projectID string
}

type adminProjectDeletionKind uint8

const (
	adminRealProjectDoc adminProjectDeletionKind = iota + 1
	adminIdempotencyMarkerDoc
)

type adminProjectStatistics struct {
	conceptCount int
	sourceCount  int
}

func adminProjectRecordFromFirestoreDoc(docID string, data map[string]interface{}) (adminProjectRecord, bool) {
	kind, record, ok := classifyAdminProjectDoc(docID, data)
	if !ok || kind != adminRealProjectDoc {
		return adminProjectRecord{}, false
	}
	return record, true
}

type adminProjectIdentityCandidate struct {
	kind      adminProjectDeletionKind
	userID    string
	projectID string
}

// adminProjectIdentityFromSuffix derives an owner only from a complete,
// authoritative stored suffix. It never treats a requested owner as a parse
// prefix, which prevents short-owner/long-owner collisions.
func adminProjectIdentityFromSuffix(docID, suffix string, kind adminProjectDeletionKind, projectID string) (adminProjectIdentityCandidate, bool) {
	if !auth.ValidPathSegment(suffix) || !strings.HasSuffix(docID, "_"+suffix) {
		return adminProjectIdentityCandidate{}, false
	}
	owner := strings.TrimSuffix(docID, "_"+suffix)
	if !auth.ValidPathSegment(owner) || owner+"_"+suffix != docID {
		return adminProjectIdentityCandidate{}, false
	}
	return adminProjectIdentityCandidate{kind: kind, userID: owner, projectID: projectID}, true
}

// classifyAdminProjectDoc validates the document key and stored identity
// before any consumer derives a storage scope. Stored user_id is authoritative
// when present. Without it, real and marker candidates independently derive an
// owner from their complete stored suffix; multiple valid interpretations are
// ambiguous and fail closed.
func classifyAdminProjectDoc(docID string, data map[string]interface{}) (adminProjectDeletionKind, adminProjectRecord, bool) {
	storedProjectID, ok := data["project_id"].(string)
	if !ok || !auth.ValidPathSegment(storedProjectID) {
		return 0, adminProjectRecord{}, false
	}

	var idempotencyKey string
	if value, exists := data["idempotency_key"]; exists {
		var ok bool
		idempotencyKey, ok = value.(string)
		if !ok || !auth.ValidPathSegment(idempotencyKey) {
			return 0, adminProjectRecord{}, false
		}
		// A document whose marker key equals its target is corrupt rather than
		// a real project with a usable idempotency marker.
		if idempotencyKey == storedProjectID {
			return 0, adminProjectRecord{}, false
		}
	}

	candidates := make([]adminProjectIdentityCandidate, 0, 2)
	if storedUserID, exists := data["user_id"]; exists {
		owner, ok := storedUserID.(string)
		if !ok || !auth.ValidPathSegment(owner) {
			return 0, adminProjectRecord{}, false
		}
		if candidate, ok := adminProjectIdentityFromSuffix(docID, storedProjectID, adminRealProjectDoc, storedProjectID); ok && candidate.userID == owner {
			candidates = append(candidates, candidate)
		}
		if idempotencyKey != "" {
			if candidate, ok := adminProjectIdentityFromSuffix(docID, idempotencyKey, adminIdempotencyMarkerDoc, storedProjectID); ok && candidate.userID == owner {
				candidates = append(candidates, candidate)
			}
		}
	} else {
		if candidate, ok := adminProjectIdentityFromSuffix(docID, storedProjectID, adminRealProjectDoc, storedProjectID); ok {
			candidates = append(candidates, candidate)
		}
		if idempotencyKey != "" {
			if candidate, ok := adminProjectIdentityFromSuffix(docID, idempotencyKey, adminIdempotencyMarkerDoc, storedProjectID); ok {
				candidates = append(candidates, candidate)
			}
		}
	}

	if len(candidates) != 1 {
		return 0, adminProjectRecord{}, false
	}
	candidate := candidates[0]
	name, _ := data["name"].(string)
	name = strings.TrimSpace(name)
	if name == "" {
		name = storedProjectID
	}
	return candidate.kind, adminProjectRecord{
		id:        docID,
		name:      name,
		userID:    candidate.userID,
		projectID: storedProjectID,
	}, true
}

// classifyAdminProjectDocForOwner is retained as a narrow compatibility seam
// for callers that already have an expected owner. Classification still comes
// entirely from the canonical document classifier.
func classifyAdminProjectDocForOwner(docID string, data map[string]interface{}, expectedUserID string) (adminProjectDeletionKind, adminProjectRecord, bool) {
	kind, record, ok := classifyAdminProjectDoc(docID, data)
	if !ok || record.userID != expectedUserID {
		return 0, adminProjectRecord{}, false
	}
	return kind, record, true
}

func adminProjectDocPotentiallyOwnedBy(docID string, data map[string]interface{}, expectedUserID string) bool {
	if !auth.ValidPathSegment(expectedUserID) {
		return false
	}
	if storedUserID, exists := data["user_id"]; exists {
		if owner, ok := storedUserID.(string); ok && owner == expectedUserID {
			return true
		}
	}
	for _, field := range []string{"project_id", "idempotency_key"} {
		if value, ok := data[field].(string); ok && docID == expectedUserID+"_"+value {
			return true
		}
	}
	return strings.HasPrefix(docID, expectedUserID+"_")
}

// adminProjectRecordForDeletion returns only validated real project records.
// Legacy real records without a stored user_id remain supported: the
// validated key owner plus matching authoritative project_id is the scope.
func adminProjectRecordForDeletion(docID string, data map[string]interface{}) (adminProjectRecord, bool) {
	kind, record, ok := classifyAdminProjectDoc(docID, data)
	if !ok || kind != adminRealProjectDoc {
		return adminProjectRecord{}, false
	}
	return record, true
}

func adminProjectRecordKey(userID, projectID string) string {
	return userID + "/" + projectID
}

func loadAdminProjectStatistics(ctx context.Context, root store.RootStore, projects []adminProjectRecord) (map[string]adminProjectStatistics, error) {
	if root == nil {
		return nil, fmt.Errorf("wiki storage is not configured")
	}

	statistics := make(map[string]adminProjectStatistics, len(projects))
	for _, project := range projects {
		scoped := root.Scope(project.userID, project.projectID)
		if scoped == nil {
			return nil, fmt.Errorf("wiki storage is not configured for project %s", adminProjectRecordKey(project.userID, project.projectID))
		}
		var err error
		scoped, err = pinStore(ctx, scoped)
		if err != nil {
			return nil, fmt.Errorf("pin project %s: %w", adminProjectRecordKey(project.userID, project.projectID), err)
		}

		concepts, err := listConceptsCacheFirst(ctx, scoped, false)
		if err != nil {
			return nil, fmt.Errorf("list concepts for project %s: %w", adminProjectRecordKey(project.userID, project.projectID), err)
		}
		sources, err := listSourcesCacheFirst(ctx, scoped)
		if err != nil {
			return nil, fmt.Errorf("list sources for project %s: %w", adminProjectRecordKey(project.userID, project.projectID), err)
		}

		statistics[adminProjectRecordKey(project.userID, project.projectID)] = adminProjectStatistics{
			conceptCount: len(concepts),
			sourceCount:  len(sources),
		}
	}
	return statistics, nil
}

func adminProjectCountsByUser(projects []adminProjectRecord) map[string]int {
	counts := make(map[string]int)
	for _, project := range projects {
		counts[project.userID]++
	}
	return counts
}

func (h *Handler) listAdminProjectRecords(ctx context.Context) ([]adminProjectRecord, error) {
	if h.firestore == nil || h.firestore.Raw() == nil {
		return nil, errFirestoreNotConfigured
	}

	iter := scopedfirestore.Collection(h.firestore.Raw(), "projects").Documents(ctx)
	defer iter.Stop()

	projects := make([]adminProjectRecord, 0)
	for {
		doc, err := iter.Next()
		if err != nil {
			if status.Code(err) == codes.NotFound || errors.Is(err, iterator.Done) {
				break
			}
			return nil, err
		}
		project, ok := adminProjectRecordFromFirestoreDoc(doc.Ref.ID, doc.Data())
		if !ok {
			continue
		}
		projects = append(projects, project)
	}
	return projects, nil
}

// AdminProjects handles GET /admin/projects.
//
//	@Summary		List all projects (admin)
//	@Description	Returns all projects from Firestore. Supports optional ?user_id query filter.
//	@Tags			admin
//	@Accept			json
//	@Produce		json
//	@Param			user_id	query		string	false	"Filter by user ID"
//	@Success		200		{object}	map[string]any
//	@Failure		401		{object}	handler.ErrorResponse
//	@Failure		403		{object}	handler.ErrorResponse
//	@Failure		500		{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Router			/api/v1/admin/projects [get]
func (h *Handler) AdminProjects(c *gin.Context) {
	if (h.firestore == nil || h.firestore.Raw() == nil) && (h.adminProjectRecordsLoader == nil || h.adminProjectStatisticsLoader == nil) {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "Firestore client is not configured"})
		return
	}

	var fs *firestore.Client
	if h.firestore != nil {
		fs = h.firestore.Raw()
	}
	ctx := c.Request.Context()
	filterUserID := strings.TrimSpace(c.Query("user_id"))

	rawProjects := make([]adminProjectRecord, 0)
	userIDs := make(map[string]bool)
	projectRecordsLoader := h.listAdminProjectRecords
	if h.adminProjectRecordsLoader != nil {
		projectRecordsLoader = h.adminProjectRecordsLoader
	}
	projectRecords, err := projectRecordsLoader(ctx)
	if err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "project list unavailable"})
		return
	}
	for _, project := range projectRecords {
		if filterUserID != "" && project.userID != filterUserID {
			continue
		}
		rawProjects = append(rawProjects, project)
		userIDs[project.userID] = true
	}

	statisticsLoader := loadAdminProjectStatistics
	if h.adminProjectStatisticsLoader != nil {
		statisticsLoader = h.adminProjectStatisticsLoader
	}
	statistics, err := statisticsLoader(ctx, h.store, rawProjects)
	if err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: projectStatisticsUnavailableMessage})
		return
	}

	// Batch-fetch user names and emails
	userMap := make(map[string]struct{ name, email string })
	for uid := range userIDs {
		if fs == nil {
			break
		}
		userDoc, err := scopedfirestore.Collection(fs, "users").Doc(uid).Get(ctx)
		if err != nil {
			continue // user might be deleted
		}
		data := userDoc.Data()
		name, _ := data["name"].(string)
		email, _ := data["email"].(string)
		if name == "" && email != "" {
			if at := strings.Index(email, "@"); at > 0 {
				name = email[:at]
			}
		}
		userMap[uid] = struct{ name, email string }{name, email}
	}

	projects := make([]adminProjectEntry, 0, len(rawProjects))
	for _, rp := range rawProjects {
		u := userMap[rp.userID]
		stats := statistics[adminProjectRecordKey(rp.userID, rp.projectID)]
		projects = append(projects, adminProjectEntry{
			ID:           rp.id,
			Name:         rp.name,
			UserID:       rp.userID,
			UserName:     u.name,
			UserEmail:    u.email,
			ProjectID:    rp.projectID,
			ConceptCount: stats.conceptCount,
			SourceCount:  stats.sourceCount,
		})
	}

	c.JSON(http.StatusOK, gin.H{"projects": projects})
}

// adminDeleteDocument is the small Firestore seam used by the destructive
// admin handlers. Keeping the seam at the document-operation boundary lets
// tests exercise the real handler validation and cleanup order without a live
// Firestore dependency.
type adminDeleteDocument struct {
	id   string
	data map[string]interface{}
}

type adminDeleteBackend interface {
	getUser(context.Context, string) (adminDeleteDocument, error)
	getProject(context.Context, string) (adminDeleteDocument, error)
	listProjects(context.Context) ([]adminDeleteDocument, error)
	listUserProjects(context.Context, string) ([]adminDeleteDocument, error)
	deleteLock(context.Context, string, string) error
	deleteProject(context.Context, string) error
	deleteProjectMetadata(context.Context, string) error
	deleteUserProjectMetadata(context.Context, string, string) error
	deleteUser(context.Context, string) error
}

type firestoreAdminDeleteBackend struct {
	fs *firestore.Client
}

func (b firestoreAdminDeleteBackend) getUser(ctx context.Context, userID string) (adminDeleteDocument, error) {
	snap, err := scopedfirestore.Collection(b.fs, "users").Doc(userID).Get(ctx)
	if err != nil {
		return adminDeleteDocument{}, err
	}
	return adminDeleteDocument{id: snap.Ref.ID, data: snap.Data()}, nil
}

func (b firestoreAdminDeleteBackend) getProject(ctx context.Context, docID string) (adminDeleteDocument, error) {
	snap, err := scopedfirestore.Collection(b.fs, "projects").Doc(docID).Get(ctx)
	if err != nil {
		return adminDeleteDocument{}, err
	}
	return adminDeleteDocument{id: snap.Ref.ID, data: snap.Data()}, nil
}

func (b firestoreAdminDeleteBackend) listProjects(ctx context.Context) ([]adminDeleteDocument, error) {
	iter := scopedfirestore.Collection(b.fs, "projects").Documents(ctx)
	defer iter.Stop()

	documents := make([]adminDeleteDocument, 0)
	for {
		doc, err := iter.Next()
		if err != nil {
			return adminDeleteProjectListResult(documents, err)
		}
		documents = append(documents, adminDeleteDocument{id: doc.Ref.ID, data: doc.Data()})
	}
}

func (b firestoreAdminDeleteBackend) listUserProjects(ctx context.Context, userID string) ([]adminDeleteDocument, error) {
	iter := scopedfirestore.Collection(b.fs, "users").Doc(userID).Collection("projects").Documents(ctx)
	defer iter.Stop()

	documents := make([]adminDeleteDocument, 0)
	for {
		doc, err := iter.Next()
		if err != nil {
			return adminDeleteProjectListResult(documents, err)
		}
		documents = append(documents, adminDeleteDocument{id: doc.Ref.ID, data: doc.Data()})
	}
}

func adminDeleteProjectListResult(documents []adminDeleteDocument, err error) ([]adminDeleteDocument, error) {
	if errors.Is(err, iterator.Done) {
		return documents, nil
	}
	return nil, err
}

func validAdminDeleteUserProjectID(projectID string) bool {
	if !auth.ValidPathSegment(projectID) {
		return false
	}
	for _, r := range projectID {
		if unicode.IsControl(r) || unicode.Is(unicode.Cf, r) || r == '\u2028' || r == '\u2029' {
			return false
		}
	}
	return true
}

func (b firestoreAdminDeleteBackend) deleteLock(ctx context.Context, userID, projectID string) error {
	return deleteAdminFirestoreDoc(ctx, scopedfirestore.Collection(b.fs, "locks").Doc(fmt.Sprintf("%s__%s", userID, projectID)))
}

func (b firestoreAdminDeleteBackend) deleteProject(ctx context.Context, docID string) error {
	return deleteAdminFirestoreDoc(ctx, scopedfirestore.Collection(b.fs, "projects").Doc(docID))
}

func (b firestoreAdminDeleteBackend) deleteProjectMetadata(ctx context.Context, docID string) error {
	return deleteAdminFirestoreDoc(ctx, scopedfirestore.Collection(b.fs, "projects").Doc(docID))
}

func (b firestoreAdminDeleteBackend) deleteUserProjectMetadata(ctx context.Context, userID, projectID string) error {
	return deleteAdminFirestoreDoc(ctx, scopedfirestore.Collection(b.fs, "users").Doc(userID).Collection("projects").Doc(projectID))
}

func (b firestoreAdminDeleteBackend) deleteUser(ctx context.Context, userID string) error {
	return deleteAdminFirestoreDoc(ctx, scopedfirestore.Collection(b.fs, "users").Doc(userID))
}

func (h *Handler) adminDeleteBackendOrError() (adminDeleteBackend, error) {
	if h.adminDeleteBackend != nil {
		return h.adminDeleteBackend, nil
	}
	if h.firestore == nil || h.firestore.Raw() == nil {
		return nil, errFirestoreNotConfigured
	}
	return firestoreAdminDeleteBackend{fs: h.firestore.Raw()}, nil
}

func logAdminDelete(operation, stage, userID, projectID string) {
	// This logger intentionally accepts only already validated identifiers and
	// never receives provider errors, object names, credentials, or document
	// payloads. Logging is diagnostic only and cannot affect cleanup.
	log.Printf("admin_delete operation=%s stage=%s user_id=%s project_id=%s", operation, stage, userID, projectID)
}

// AdminDeleteProject handles DELETE /admin/projects/{id}.
//
//	@Summary		Delete a project (admin)
//	@Description	Deletes a project: removes GCS data, Firestore project doc, and lock doc.
//	@Tags			admin
//	@Accept			json
//	@Produce		json
//	@Param			id	path		string	true	"Project doc ID ({userID}_{projectID})"
//	@Success		200	{object}	map[string]any
//	@Failure		401	{object}	handler.ErrorResponse
//	@Failure		403	{object}	handler.ErrorResponse
//	@Failure		404	{object}	handler.ErrorResponse
//	@Failure		500	{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Router			/api/v1/admin/projects/{id} [delete]
func (h *Handler) AdminDeleteProject(c *gin.Context) {
	docID := c.Param("id")
	keyUserID, keyProjectID := splitProjectDocID(docID)
	if !validAdminProjectSegments(keyUserID, keyProjectID) {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "invalid project doc ID"})
		return
	}
	backend, err := h.adminDeleteBackendOrError()
	if err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "Firestore client is not configured"})
		return
	}

	ctx := c.Request.Context()
	logAdminDelete("project", "get", keyUserID, keyProjectID)

	doc, err := backend.getProject(ctx, docID)
	if err != nil {
		if status.Code(err) == codes.NotFound {
			c.JSON(http.StatusNotFound, handler.ErrorResponse{Error: "project not found"})
			return
		}
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "project unavailable"})
		return
	}

	// The route key is untrusted input. Resolve the fetched snapshot and use
	// only the record whose stored owner and project identity exactly match the
	// safe key before checking capability or constructing any cleanup scope.
	kind, record, ok := classifyAdminProjectDoc(doc.id, doc.data)
	if doc.id != docID || !ok || kind != adminRealProjectDoc || record.id != docID {
		logAdminDelete("project", "validation_failed", keyUserID, keyProjectID)
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "project delete unavailable"})
		return
	}
	logAdminDelete("project", "validated", record.userID, record.projectID)

	if err := requireGCSProjectPrefixDeleter(h.store); err != nil {
		logAdminDelete("project", "capability_unavailable", record.userID, record.projectID)
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "project delete unavailable"})
		return
	}

	if err := deleteAdminProjectResources(ctx,
		func(ctx context.Context) error {
			logAdminDelete("project", "gcs", record.userID, record.projectID)
			return deleteGCSProjectPrefix(ctx, h.store, record.userID, record.projectID)
		},
		func(ctx context.Context) error {
			logAdminDelete("project", "lock", record.userID, record.projectID)
			return backend.deleteLock(ctx, record.userID, record.projectID)
		},
		func(ctx context.Context) error {
			logAdminDelete("project", "project", record.userID, record.projectID)
			return backend.deleteProject(ctx, record.id)
		},
	); err != nil {
		logAdminDelete("project", "cleanup_failed", record.userID, record.projectID)
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "project delete unavailable"})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"status":  "deleted",
		"id":      record.id,
		"user_id": record.userID,
		"name":    record.name,
	})
}

// AdminRenameProject handles PATCH /admin/projects/{id}.
//
//	@Summary		Rename a project (admin)
//	@Description	Updates the name field on a Firestore project document. The JSON body is limited to 1024 bytes; name is trimmed and must be 1-64 Unicode code points.
//	@Tags			admin
//	@Accept			json
//	@Produce		json
//	@Param			id		path		string	true	"Project doc ID ({userID}_{projectID})"
//	@Param			body	body	renameProjectRequest	true	"New project name"
//	@Success		200		{object}	adminRenameProjectResponse
//	@Failure		400		{object}	handler.ErrorResponse
//	@Failure		401		{object}	handler.ErrorResponse
//	@Failure		403		{object}	handler.ErrorResponse
//	@Failure		404		{object}	handler.ErrorResponse
//	@Failure		413		{object}	handler.ErrorResponse
//	@Failure		500		{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Router			/api/v1/admin/projects/{id} [patch]
func (h *Handler) AdminRenameProject(c *gin.Context) {
	docID := c.Param("id")
	uid, pid := splitProjectDocID(docID)
	if pid == "" {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "invalid project doc ID"})
		return
	}

	c.Request.Body = http.MaxBytesReader(c.Writer, c.Request.Body, maxRenameRequestBytes)
	var body renameProjectRequest
	if err := decodeRenameProjectJSON(c.Request.Body, &body); err != nil {
		if errors.Is(err, errRenameBodyTooLarge) {
			c.JSON(http.StatusRequestEntityTooLarge, handler.ErrorResponse{Error: "request body too large"})
			return
		}
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "invalid JSON: " + err.Error()})
		return
	}
	name, err := normalizeProjectName(body.Name)
	if err != nil {
		if strings.TrimSpace(body.Name) == "" {
			c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "name is required"})
			return
		}
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: err.Error()})
		return
	}
	if h.firestore == nil || h.firestore.Raw() == nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "Firestore client is not configured"})
		return
	}

	ctx := c.Request.Context()
	adapter := h.projectRenameTransaction
	if adapter == nil {
		adapter = firestoreProjectRenameTransaction{client: h.firestore.Raw()}
	}
	err = adapter.RenameProject(ctx, uid, pid, name, func(classifiedDocID string, data map[string]interface{}) bool {
		kind, record, ok := classifyAdminProjectDoc(classifiedDocID, data)
		return ok && kind == adminRealProjectDoc && record.userID == uid && record.projectID == pid
	})
	if err != nil {
		if errors.Is(err, errProjectNotFound) || status.Code(err) == codes.NotFound {
			c.JSON(http.StatusNotFound, handler.ErrorResponse{Error: "project not found"})
			return
		}
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "project update unavailable"})
		return
	}

	logProjectRename("updated", uid, pid)
	c.JSON(http.StatusOK, adminRenameProjectResponse{ID: docID, Name: name, UserID: uid})
}

// AdminRebuildIndex handles POST /admin/projects/{id}/rebuild-index.
//
//	@Summary		Rebuild index for a project (admin)
//	@Description	Triggers an index rebuild for the specified project using GCS-scoped data.
//	@Tags			admin
//	@Accept			json
//	@Produce		json
//	@Param			id	path		string	true	"Project doc ID ({userID}_{projectID})"
//	@Success		200	{object}	map[string]any
//	@Failure		400	{object}	handler.ErrorResponse
//	@Failure		401	{object}	handler.ErrorResponse
//	@Failure		403	{object}	handler.ErrorResponse
//	@Failure		404	{object}	handler.ErrorResponse
//	@Failure		409	{object}	handler.ErrorResponse
//	@Failure		500	{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Router			/api/v1/admin/projects/{id}/rebuild-index [post]
func (h *Handler) AdminRebuildIndex(c *gin.Context) {
	docID := c.Param("id")
	parsedUID, parsedPID := splitProjectDocID(docID)
	if parsedPID == "" || !auth.ValidPathSegment(parsedUID) || !auth.ValidPathSegment(parsedPID) {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "invalid project doc ID"})
		return
	}
	ctx := c.Request.Context()
	record, err := h.resolveAdminProjectRecord(ctx, docID)
	if err != nil {
		if errors.Is(err, errFirestoreNotConfigured) {
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "Firestore client is not configured"})
			return
		}
		if status.Code(err) == codes.NotFound {
			c.JSON(http.StatusNotFound, handler.ErrorResponse{Error: "project not found"})
			return
		}
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: generatedDataUnavailableMessage})
		return
	}
	uid, pid := record.userID, record.projectID
	if h.store != nil {
		projectStore := h.store.Scope(uid, pid)
		if guarded, ok := projectStore.(store.GenerationAware); ok {
			exists, err := guarded.HasCurrentManifest(ctx)
			if err != nil {
				c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "generated output unavailable"})
				return
			}
			if exists {
				if rebuilder, ok := projectStore.(store.GenerationRebuilder); ok {
					h.handleGenerationRebuild(c, uid, pid, rebuilder)
					return
				}
				c.JSON(http.StatusConflict, handler.ErrorResponse{Error: "generated output is managed by the pipeline; run the pipeline"})
				return
			}
		}
	}

	// Use injected rebuildIndex if available
	if h.rebuildIndex != nil {
		next, err := h.rebuildIndex(ctx, uid, pid)
		if err != nil {
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: generatedDataUnavailableMessage})
			return
		}
		h.invalidateCachesAfterRebuild(uid, pid)
		c.JSON(http.StatusOK, gin.H{
			"status": "ok",
			"entries": gin.H{
				"concept": len(next.Concept),
				"source":  len(next.Source),
			},
		})
		return
	}

	if h.firestore == nil || h.firestore.Raw() == nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "Firestore client is not configured"})
		return
	}
	if h.store == nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "wiki storage is not configured"})
		return
	}
	fs := h.firestore.Raw()

	// Acquire lock
	if err := acquireRebuildIndexLock(ctx, fs, uid, pid, time.Now()); err != nil {
		if errors.Is(err, errRebuildIndexLocked) {
			c.JSON(http.StatusConflict, handler.ErrorResponse{Error: "rebuild index already running"})
			return
		}
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: generatedDataUnavailableMessage})
		return
	}
	wikiStore := h.store.Scope(uid, pid)
	var releaseLegacy func() error
	if session, ok := wikiStore.(store.LegacyGenerationWriteSession); ok {
		locked, release, err := session.BeginLegacyGenerationWrite(ctx)
		if err != nil {
			cleanupErr := finishRebuild(nil, func() error { return releaseRebuildIndexLock(context.Background(), fs, uid, pid) })
			if cleanupErr != nil || errors.Is(err, store.ErrLeaseCleanup) {
				c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: generatedDataUnavailableMessage})
				return
			}
			if errors.Is(err, store.ErrGenerationManaged) {
				c.JSON(http.StatusConflict, handler.ErrorResponse{Error: "generated output is managed by the pipeline; run the pipeline"})
			} else {
				c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "generated data unavailable"})
			}
			return
		}
		releaseLegacy = func() error { return release(context.Background()) }
		wikiStore = locked
	}
	next, err := wikiindex.Rebuild(ctx, newWikiIndexStore(wikiStore))
	if err = finishRebuild(err, releaseLegacy, func() error { return releaseRebuildIndexLock(context.Background(), fs, uid, pid) }); err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "generated data unavailable"})
		return
	}

	h.invalidateCachesAfterRebuild(uid, pid)
	c.JSON(http.StatusOK, gin.H{
		"status": "ok",
		"entries": gin.H{
			"concept": len(next.Concept),
			"source":  len(next.Source),
		},
	})
}

func (h *Handler) handleGenerationRebuild(c *gin.Context, uid, pid string, rebuilder store.GenerationRebuilder) {
	result, err := rebuilder.RebuildIndexGeneration(c.Request.Context(), planSyntoGeneration)
	if err != nil {
		statusCode := http.StatusInternalServerError
		failure := "generation_rebuild_failed"
		if errors.Is(err, store.ErrGenerationMismatch) {
			statusCode = http.StatusConflict
			failure = "cas_conflict"
		}
		c.JSON(statusCode, gin.H{"status": failure, "error": "generated data unavailable"})
		return
	}
	h.invalidateCachesAfterRebuild(uid, pid)
	c.JSON(http.StatusOK, result)
}

// AdminPipelineTrigger handles POST /admin/projects/{id}/pipeline.
//
//	@Summary		Trigger pipeline for a project (admin)
//	@Description	Invokes the Cloud Run worker job for the specified project. Optional clean_rebuild/stage overrides may be provided in the JSON request body.
//	@Tags			admin
//	@Accept			json
//	@Produce		json
//	@Param			id		path	string	true	"Project doc ID ({userID}_{projectID})"
//	@Param			body	body	adminPipelineTriggerRequest	false	"Optional pipeline stage and clean rebuild flags"
//	@Success		202	{object}	adminPipelineTriggerResponse
//	@Failure		400	{object}	handler.ErrorResponse
//	@Failure		401	{object}	handler.ErrorResponse
//	@Failure		403	{object}	handler.ErrorResponse
//	@Failure		404	{object}	handler.ErrorResponse
//	@Failure		409	{object}	handler.ErrorResponse
//	@Failure		500	{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Router			/api/v1/admin/projects/{id}/pipeline [post]
func (h *Handler) AdminPipelineTrigger(c *gin.Context) {
	docID := c.Param("id")
	project, err := h.resolveAdminProjectRecord(c.Request.Context(), docID)
	if err != nil {
		if errors.Is(err, errFirestoreNotConfigured) {
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "Firestore client is not configured"})
			return
		}
		if errors.Is(err, errInvalidAdminProjectRecord) || status.Code(err) == codes.NotFound {
			c.JSON(http.StatusNotFound, handler.ErrorResponse{Error: "project not found"})
			return
		}
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: pipelineUnavailableMessage})
		return
	}
	uid, pid := project.userID, project.projectID
	var req adminPipelineTriggerRequest
	if c.Request.Body != nil && c.Request.ContentLength != 0 {
		dec := json.NewDecoder(c.Request.Body)
		if err := dec.Decode(&req); err != nil && !errors.Is(err, io.EOF) {
			c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "invalid request body"})
			return
		}
	}
	stage := strings.TrimSpace(req.Stage)
	if stage == "" {
		stage = pipelineStageFull
	}
	if _, err := workerArgsForStage(stage); err != nil {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "invalid stage; use full or suggested-queries"})
		return
	}
	if req.CleanRebuild && stage != pipelineStageFull {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "clean_rebuild is only valid for full pipeline stage"})
		return
	}
	ctx := c.Request.Context()

	// Admin bypasses daily/cooldown/new-raw/demo quota but still blocks concurrent runs.
	alreadyRunning, err := h.isPipelineRunning(ctx, uid, pid)
	if err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: pipelineStatusUnavailableMessage})
		return
	}
	if alreadyRunning {
		c.JSON(http.StatusConflict, handler.ErrorResponse{Error: "pipeline is already running"})
		return
	}

	reservationID := ""
	if admission, ok := h.effectiveQuotaStore().(pipelineAdmissionStore); ok {
		reservationID, err = newPipelineReservationID()
		if err != nil {
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: pipelineUnavailableMessage})
			return
		}
		reserved, reserveErr := admission.ReserveAdminPipelineAdmission(ctx, reservationID, uid, pid, time.Now().UTC(), false)
		if reserveErr != nil {
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: pipelineUnavailableMessage})
			return
		}
		if !reserved {
			c.JSON(http.StatusConflict, handler.ErrorResponse{Error: "pipeline is already running"})
			return
		}
	}
	executionID, err := h.invokePipelineJobStageWithReservation(ctx, uid, pid, req.CleanRebuild, stage, reservationID)
	if err != nil {
		if reservationID != "" && !errors.Is(err, errPipelineInvocationOutcomeUnknown) {
			if admission, ok := h.effectiveQuotaStore().(pipelineAdmissionStore); ok {
				if releaseErr := admission.ReleaseQuotaReservation(context.Background(), reservationID); releaseErr != nil {
					log.Print("admin pipeline admission release pending reconciliation")
				}
			}
		}
		if errors.Is(err, auth.ErrAccountInactive) {
			c.JSON(http.StatusForbidden, handler.ErrorResponse{Error: err.Error()})
			return
		}
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: pipelineUnavailableMessage})
		return
	}
	if reservationID != "" && h.localPipeline == nil {
		if qs := h.effectiveQuotaStore(); qs != nil {
			if linkErr := qs.LinkQuotaReservation(ctx, reservationID, executionID); linkErr != nil {
				log.Print("admin pipeline admission link pending reconciliation")
			}
		}
	}
	if req.CleanRebuild {
		log.Print("admin pipeline triggered clean_rebuild=true")
	} else if stage == pipelineStageSuggestedQueries {
		log.Print("admin pipeline triggered stage=suggested-queries")
	} else {
		log.Print("admin pipeline triggered")
	}

	c.JSON(http.StatusAccepted, adminPipelineTriggerResponse{
		Status:       "accepted",
		ExecutionID:  executionID,
		CleanRebuild: req.CleanRebuild,
		Stage:        stage,
	})
}

// AdminPipelineStatus handles GET /admin/projects/{id}/pipeline/status?execution_id=...
//
//	@Summary		Admin pipeline execution status
//	@Description	Returns the exact Cloud Run execution for the requested project. Ownership mismatches return not found.
//	@Tags			admin
//	@Produce		json
//	@Param			id		path	string	true	"Project doc ID ({userID}_{projectID})"
//	@Param			execution_id	query	string	true	"Cloud Run execution ID"
//	@Success		200	{object}	adminPipelineStatusResponse
//	@Failure		400	{object}	handler.ErrorResponse
//	@Failure		401	{object}	handler.ErrorResponse
//	@Failure		403	{object}	handler.ErrorResponse
//	@Failure		404	{object}	handler.ErrorResponse
//	@Failure		500	{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Router			/api/v1/admin/projects/{id}/pipeline/status [get]
//
// The project doc ID supplies the exact execution owner; mismatches are not exposed.
func (h *Handler) AdminPipelineStatus(c *gin.Context) {
	project, err := h.resolveAdminProjectRecord(c.Request.Context(), c.Param("id"))
	if err != nil {
		if errors.Is(err, errInvalidAdminProjectRecord) || status.Code(err) == codes.NotFound {
			c.JSON(http.StatusNotFound, handler.ErrorResponse{Error: "project not found"})
			return
		}
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: pipelineStatusUnavailableMessage})
		return
	}
	uid, pid := project.userID, project.projectID
	executionID, err := validatePipelineExecutionID(strings.TrimSpace(c.Query("execution_id")))
	if err != nil {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "execution_id is required"})
		return
	}
	execution, err := h.pipelineExecutionStatusForOwner(c.Request.Context(), executionID, uid, pid)
	if err != nil {
		if errors.Is(err, errPipelineExecutionNotFound) {
			c.JSON(http.StatusNotFound, handler.ErrorResponse{Error: errPipelineExecutionNotFound.Error()})
			return
		}
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: pipelineStatusUnavailableMessage})
		return
	}
	c.JSON(http.StatusOK, adminPipelineStatusResponse{ProjectID: pid, LastExecution: execution})
}

// AdminListUsers handles GET /admin/users.
//
//	@Summary		List all users (admin)
//	@Description	Returns all users from Firestore. Supports optional ?role=admin query filter.
//	@Tags			admin
//	@Accept			json
//	@Produce		json
//	@Param			role	query		string	false	"Filter by role (e.g. admin)"
//	@Success		200		{object}	map[string]any
//	@Failure		401		{object}	handler.ErrorResponse
//	@Failure		403		{object}	handler.ErrorResponse
//	@Failure		500		{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Router			/api/v1/admin/users [get]
func (h *Handler) AdminListUsers(c *gin.Context) {
	if management, ok := h.consumerVerifier.(managementConsumer); ok {
		remoteUsers, err := management.ManagementUsers(c.Request.Context(), requestUserCredential(c))
		if err != nil {
			statusCode, message := managementConsumerError(err)
			c.JSON(statusCode, handler.ErrorResponse{Error: message})
			return
		}
		projectRecords, err := h.listAdminProjectRecords(c.Request.Context())
		if err != nil {
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "user project list unavailable"})
			return
		}
		projectCounts := adminProjectCountsByUser(projectRecords)
		users := make([]adminUserEntry, 0, len(remoteUsers))
		for _, user := range remoteUsers {
			users = append(users, adminUserEntry{Status: user.Status, ID: user.ID, Name: user.Name, Email: user.Email,
				Role: user.Role, ScopeStates: convertManagementScopeStates(user.ScopeStates), ProjectCount: projectCounts[user.ID]})
		}
		c.JSON(http.StatusOK, gin.H{"users": users})
		return
	}
	if h.firestore == nil || h.firestore.Raw() == nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "Firestore client is not configured"})
		return
	}

	fs := h.firestore.Raw()
	ctx := c.Request.Context()
	filterRole := strings.TrimSpace(c.Query("role"))
	projectRecords, err := h.listAdminProjectRecords(ctx)
	if err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "user project list unavailable"})
		return
	}
	projectCounts := adminProjectCountsByUser(projectRecords)

	var iter *firestore.DocumentIterator
	if filterRole != "" {
		iter = scopedfirestore.Collection(fs, "users").Where("role", "==", filterRole).Documents(ctx)
	} else {
		iter = scopedfirestore.Collection(fs, "users").Documents(ctx)
	}
	defer iter.Stop()

	users := make([]adminUserEntry, 0)
	for {
		doc, err := iter.Next()
		if err != nil {
			if status.Code(err) == codes.NotFound || errors.Is(err, iterator.Done) {
				break
			}
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "user list unavailable"})
			return
		}
		data := doc.Data()
		name, _ := data["name"].(string)
		email, _ := data["email"].(string)
		role, _ := data["role"].(string)
		accountStatus, validStatus := data["status"].(string)
		if _, exists := data["status"]; exists && !validStatus {
			accountStatus = "unknown"
		}
		if _, exists := data["status"]; !exists || accountStatus == "" {
			accountStatus = auth.AccountActive
		}
		// Fallback: derive display name from email if name is empty
		if name == "" && email != "" {
			if at := strings.Index(email, "@"); at > 0 {
				name = email[:at]
			} else {
				name = email
			}
		}
		users = append(users, adminUserEntry{
			Status:       accountStatus,
			ID:           doc.Ref.ID,
			Name:         name,
			Email:        email,
			Role:         role,
			ProjectCount: projectCounts[doc.Ref.ID],
		})
	}

	c.JSON(http.StatusOK, gin.H{"users": users})
}

// AdminUpdateUser handles PATCH /admin/users/{id}.
//
//	@Summary		Update a user (admin)
//	@Description	Updates a user's role or active/suspended status without deleting data.
//	@Tags			admin
//	@Accept			json
//	@Produce		json
//	@Param			id		path		string	true	"User ID"
//	@Param			body	body		object{role=string,status=string}	true	"Role and/or account status (active, suspended)"
//	@Success		200		{object}	map[string]any
//	@Failure		400		{object}	handler.ErrorResponse
//	@Failure		401		{object}	handler.ErrorResponse
//	@Failure		403		{object}	handler.ErrorResponse
//	@Failure		404		{object}	handler.ErrorResponse
//	@Failure		500		{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Router			/api/v1/admin/users/{id} [patch]
func (h *Handler) AdminUpdateUser(c *gin.Context) {
	userID := c.Param("id")
	var body struct {
		Role        *string `json:"role"`
		Status      *string `json:"status"`
		Scope       *string `json:"scope"`
		Action      *string `json:"action"`
		OperationID *string `json:"operation_id"`
	}
	if err := c.ShouldBindJSON(&body); err != nil {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "invalid JSON"})
		return
	}
	if body.Role != nil {
		trimmed := strings.TrimSpace(*body.Role)
		body.Role = &trimmed
	}
	if body.Status != nil {
		trimmed := strings.TrimSpace(*body.Status)
		body.Status = &trimmed
	}
	if management, ok := h.consumerVerifier.(managementConsumer); ok {
		credential := requestUserCredential(c)
		if body.Scope != nil || body.Action != nil || body.OperationID != nil {
			if h.authManagementBridge {
				c.JSON(http.StatusConflict, handler.ErrorResponse{Error: "scope changes are disabled until central cutover"})
				return
			}
			if body.Scope == nil || body.Action == nil || body.OperationID == nil || body.Role != nil || body.Status != nil {
				c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "scope, action, and operation_id are required"})
				return
			}
			request := authconsumer.ManagementGrantRequest{SchemaVersion: 1, OperationID: strings.TrimSpace(*body.OperationID),
				TargetUserID: userID, Scope: strings.TrimSpace(*body.Scope), Action: strings.TrimSpace(*body.Action)}
			result, err := management.GrantManagement(c.Request.Context(), credential, request)
			if errors.Is(err, authconsumer.ErrUnavailable) {
				readback, readErr := management.ReadManagementOperation(c.Request.Context(), credential, request.OperationID)
				if readErr == nil {
					if readback.TargetID != userID || readback.Scope != request.Scope {
						c.JSON(http.StatusConflict, handler.ErrorResponse{Error: "management operation ID conflict"})
						return
					}
					result, err = readback, nil
				} else if errors.Is(readErr, authconsumer.ErrNotFound) {
					err = authconsumer.ErrUnavailable
				} else {
					err = readErr
				}
			}
			if err != nil {
				statusCode, message := managementConsumerError(err)
				c.JSON(statusCode, handler.ErrorResponse{Error: message})
				return
			}
			c.JSON(http.StatusOK, result)
			return
		}
		if h.authManagementBridge {
			if body.Role == nil && body.Status == nil {
				c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "role or status is required"})
				return
			}
			legacy, ok := h.consumerVerifier.(legacyAccountManagementConsumer)
			if !ok {
				c.JSON(http.StatusServiceUnavailable, handler.ErrorResponse{Error: "Auth account authority unavailable"})
				return
			}
			if err := legacy.UpdateLegacyAccount(c.Request.Context(), credential, userID, body.Role, body.Status); err != nil {
				statusCode, message := managementConsumerError(err)
				c.JSON(statusCode, handler.ErrorResponse{Error: message})
				return
			}
			c.JSON(http.StatusOK, gin.H{"status": "updated", "id": userID})
			return
		}
		if body.Status != nil && body.Role == nil {
			if err := management.UpdateAccountStatus(c.Request.Context(), credential, userID, strings.TrimSpace(*body.Status)); err != nil {
				statusCode, message := managementConsumerError(err)
				c.JSON(statusCode, handler.ErrorResponse{Error: message})
				return
			}
			c.JSON(http.StatusOK, gin.H{"status": "updated", "id": userID})
			return
		}
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "role updates are replaced by explicit management scope operations"})
		return
	}
	if h.firestore == nil || h.firestore.Raw() == nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "Firestore client is not configured"})
		return
	}
	err := auth.UpdateAccount(c.Request.Context(), h.firestore.Raw(), c.GetString("userID"), userID, body.Role, body.Status)
	if err != nil {
		code := http.StatusInternalServerError
		message := "account update unavailable"
		switch {
		case errors.Is(err, auth.ErrAccountUpdateInvalid):
			code, message = http.StatusBadRequest, err.Error()
		case errors.Is(err, auth.ErrAccountAdminRequired):
			code, message = http.StatusForbidden, err.Error()
		case errors.Is(err, auth.ErrAccountSelfSuspension), errors.Is(err, auth.ErrAccountLastAdmin):
			code, message = http.StatusConflict, err.Error()
		case status.Code(err) == codes.NotFound:
			code, message = http.StatusNotFound, "user not found"
		}
		c.JSON(code, handler.ErrorResponse{Error: message})
		return
	}
	c.JSON(http.StatusOK, gin.H{"status": "updated", "id": userID})
}

// AdminDeleteUser handles DELETE /admin/users/{id}.
//
//	@Summary		Delete a user (admin)
//	@Description	Deletes a user and all their projects (GCS data + Firestore docs + locks).
//	@Tags			admin
//	@Accept			json
//	@Produce		json
//	@Param			id	path		string	true	"User ID"
//	@Success		200	{object}	map[string]any
//	@Failure		401	{object}	handler.ErrorResponse
//	@Failure		403	{object}	handler.ErrorResponse
//	@Failure		404	{object}	handler.ErrorResponse
//	@Failure		500	{object}	handler.ErrorResponse
//	@Security		BearerAuth
//	@Router			/api/v1/admin/users/{id} [delete]
func (h *Handler) AdminDeleteUser(c *gin.Context) {
	userID := c.Param("id")
	if !auth.ValidPathSegment(userID) {
		c.JSON(http.StatusBadRequest, handler.ErrorResponse{Error: "invalid user ID"})
		return
	}
	backend, err := h.adminDeleteBackendOrError()
	if err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "Firestore client is not configured"})
		return
	}

	ctx := c.Request.Context()
	logAdminDelete("user", "get", userID, "")

	management, remoteAuth := h.consumerVerifier.(managementConsumer)
	if remoteAuth {
		users, err := management.ManagementUsers(ctx, requestUserCredential(c))
		if err != nil {
			statusCode, message := managementConsumerError(err)
			c.JSON(statusCode, handler.ErrorResponse{Error: message})
			return
		}
		found := false
		for _, user := range users {
			if user.ID == userID {
				found = true
				break
			}
		}
		if !found {
			c.JSON(http.StatusNotFound, handler.ErrorResponse{Error: "user not found"})
			return
		}
	} else {
		// Local development keeps its direct Auth store adapter. Production uses
		// Auth's management API so the BFF never reads the private users store.
		userDocument, err := backend.getUser(ctx, userID)
		if err != nil {
			if status.Code(err) == codes.NotFound {
				c.JSON(http.StatusNotFound, handler.ErrorResponse{Error: "user not found"})
				return
			}
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "user unavailable"})
			return
		}
		if userDocument.id != userID {
			logAdminDelete("user", "validation_failed", userID, "")
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "user delete unavailable"})
			return
		}
	}
	if err := requireGCSProjectPrefixDeleter(h.store); err != nil {
		logAdminDelete("user", "capability_unavailable", userID, "")
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "user delete unavailable"})
		return
	}

	// Enumerate and validate every snapshot that could belong to this user
	// before the first GCS, lock, project, marker, or user delete. Real project
	// records and idempotency markers share this collection but have different
	// cleanup behavior.
	documents, err := backend.listProjects(ctx)
	if err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "user delete unavailable"})
		return
	}
	projects := make([]adminProjectRecord, 0, len(documents))
	markers := make([]adminProjectRecord, 0, len(documents))
	for _, doc := range documents {
		kind, record, ok := classifyAdminProjectDoc(doc.id, doc.data)
		if !ok {
			if !adminProjectDocPotentiallyOwnedBy(doc.id, doc.data, userID) {
				continue
			}
			logAdminDelete("user", "validation_failed", userID, "")
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "user delete unavailable"})
			return
		}
		// Classification establishes the canonical owner before the requested
		// owner is compared. A valid foreign document must not be selected by a
		// shorter requested-owner prefix.
		if record.userID != userID || record.id != doc.id {
			continue
		}
		switch kind {
		case adminRealProjectDoc:
			projects = append(projects, record)
			logAdminDelete("user", "validated", record.userID, record.projectID)
		case adminIdempotencyMarkerDoc:
			markers = append(markers, record)
			logAdminDelete("user", "marker_validated", record.userID, record.projectID)
		default:
			logAdminDelete("user", "validation_failed", userID, "")
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "user delete unavailable"})
			return
		}
	}

	projectIDs := make([]string, 0, len(projects))
	projectRecords := make(map[string]adminProjectRecord, len(projects))
	for _, project := range projects {
		projectIDs = append(projectIDs, project.id)
		projectRecords[project.id] = project
	}
	markerIDs := make([]string, 0, len(markers))
	markerRecords := make(map[string]adminProjectRecord, len(markers))
	for _, marker := range markers {
		markerIDs = append(markerIDs, marker.id)
		markerRecords[marker.id] = marker
	}
	sort.Strings(projectIDs)
	sort.Strings(markerIDs)

	userProjectDocuments, err := backend.listUserProjects(ctx, userID)
	if err != nil {
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "user delete unavailable"})
		return
	}
	userProjectIDs := make([]string, 0, len(userProjectDocuments))
	for _, doc := range userProjectDocuments {
		if !validAdminDeleteUserProjectID(doc.id) {
			logAdminDelete("user", "validation_failed", userID, "")
			c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "user delete unavailable"})
			return
		}
		userProjectIDs = append(userProjectIDs, doc.id)
	}
	sort.Strings(userProjectIDs)

	if err := deleteAdminUserResourcesWithUserProjects(ctx, projectIDs, markerIDs, userProjectIDs, func(ctx context.Context, projectID string) error {
		project, ok := projectRecords[projectID]
		if !ok {
			return errAdminDeleteCleanup
		}
		return deleteAdminProjectResources(ctx,
			func(ctx context.Context) error {
				logAdminDelete("user", "gcs", project.userID, project.projectID)
				return deleteGCSProjectPrefix(ctx, h.store, project.userID, project.projectID)
			},
			func(ctx context.Context) error {
				logAdminDelete("user", "lock", project.userID, project.projectID)
				return backend.deleteLock(ctx, project.userID, project.projectID)
			},
			func(ctx context.Context) error {
				logAdminDelete("user", "project", project.userID, project.projectID)
				return backend.deleteProject(ctx, project.id)
			},
		)
	}, func(ctx context.Context, markerID string) error {
		marker, ok := markerRecords[markerID]
		if !ok {
			return errAdminDeleteCleanup
		}
		logAdminDelete("user", "marker", marker.userID, marker.projectID)
		return backend.deleteProjectMetadata(ctx, marker.id)
	}, func(ctx context.Context, projectID string) error {
		logAdminDelete("user", "user_project", userID, projectID)
		return backend.deleteUserProjectMetadata(ctx, userID, projectID)
	}, func(ctx context.Context) error {
		logAdminDelete("user", "user", userID, "")
		if remoteAuth {
			return management.DeleteAccount(ctx, requestUserCredential(c), userID)
		}
		return backend.deleteUser(ctx, userID)
	}); err != nil {
		logAdminDelete("user", "cleanup_failed", userID, "")
		if remoteAuth && errors.Is(err, authconsumer.ErrNotFound) {
			c.JSON(http.StatusNotFound, handler.ErrorResponse{Error: "user not found"})
			return
		}
		c.JSON(http.StatusInternalServerError, handler.ErrorResponse{Error: "user delete unavailable"})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"status": "deleted",
		"id":     userID,
	})
}

type gcsProjectPrefixDeleter interface {
	DeleteProjectPrefix(context.Context, string, string) (int, error)
}

var errAdminDeleteCleanup = errors.New("admin cleanup failed")

// deleteAdminProjectResources is deliberately ordered. A project document is
// removed only after its external GCS prefix and Firestore lock cleanup have
// succeeded. This is not atomic across providers: a later failure can leave
// partial progress, and a retry repeats the idempotent cleanup steps.
func deleteAdminProjectResources(ctx context.Context, deleteGCS, deleteLock, deleteProject func(context.Context) error) error {
	for _, cleanup := range []func(context.Context) error{deleteGCS, deleteLock, deleteProject} {
		if cleanup == nil {
			return errAdminDeleteCleanup
		}
		if err := cleanup(ctx); err != nil {
			return errors.Join(errAdminDeleteCleanup, err)
		}
	}
	return nil
}

// deleteAdminUserResourcesWithUserProjects deletes real projects, then owned
// idempotency marker metadata, then user-scoped project metadata, then the
// user document. A retry re-enumerates whichever documents remain as anchors
// for convergent cleanup.
func deleteAdminUserResourcesWithUserProjects(ctx context.Context, projectIDs, markerIDs, userProjectIDs []string, deleteProject func(context.Context, string) error, deleteMarker func(context.Context, string) error, deleteUserProject func(context.Context, string) error, deleteUser func(context.Context) error) error {
	if deleteProject == nil || deleteMarker == nil || deleteUserProject == nil || deleteUser == nil {
		return errAdminDeleteCleanup
	}
	for _, projectID := range projectIDs {
		if err := deleteProject(ctx, projectID); err != nil {
			return errors.Join(errAdminDeleteCleanup, err)
		}
	}
	for _, markerID := range markerIDs {
		if err := deleteMarker(ctx, markerID); err != nil {
			return errors.Join(errAdminDeleteCleanup, err)
		}
	}
	for _, userProjectID := range userProjectIDs {
		if err := deleteUserProject(ctx, userProjectID); err != nil {
			return errors.Join(errAdminDeleteCleanup, err)
		}
	}
	if err := deleteUser(ctx); err != nil {
		return errors.Join(errAdminDeleteCleanup, err)
	}
	return nil
}

func deleteAdminUserResourcesWithMarkers(ctx context.Context, projectIDs, markerIDs []string, deleteProject func(context.Context, string) error, deleteMarker func(context.Context, string) error, deleteUser func(context.Context) error) error {
	return deleteAdminUserResourcesWithUserProjects(ctx, projectIDs, markerIDs, nil, deleteProject, deleteMarker, func(context.Context, string) error { return nil }, deleteUser)
}

func deleteAdminUserResources(ctx context.Context, projectIDs []string, deleteProject func(context.Context, string) error, deleteUser func(context.Context) error) error {
	return deleteAdminUserResourcesWithMarkers(ctx, projectIDs, nil, deleteProject, func(context.Context, string) error { return nil }, deleteUser)
}

func requireGCSProjectPrefixDeleter(client any) error {
	if client == nil {
		return errAdminDeleteStorageUnsupported
	}
	if _, ok := client.(gcsProjectPrefixDeleter); !ok {
		return errAdminDeleteStorageUnsupported
	}
	return nil
}

func deleteAdminFirestoreDoc(ctx context.Context, ref *firestore.DocumentRef) error {
	if ref == nil {
		return errAdminDeleteCleanup
	}
	_, err := ref.Delete(ctx)
	if status.Code(err) == codes.NotFound {
		return nil
	}
	return err
}

func deleteGCSProjectPrefix(ctx context.Context, client any, userID, projectID string) error {
	if !validAdminProjectSegments(userID, projectID) {
		return errAdminDeleteCleanup
	}
	if err := requireGCSProjectPrefixDeleter(client); err != nil {
		return err
	}
	deleter := client.(gcsProjectPrefixDeleter)
	_, err := deleter.DeleteProjectPrefix(ctx, userID, projectID)
	if errors.Is(err, storage.ErrObjectNotExist) || status.Code(err) == codes.NotFound {
		return nil
	}
	return err
}
