CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS documents (
    document_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    scope TEXT NOT NULL,
    tenant_id TEXT,
    status TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    PRIMARY KEY (document_id, version)
);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id TEXT NOT NULL,
    index_version TEXT NOT NULL,
    document_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    start_char INTEGER NOT NULL,
    end_char INTEGER NOT NULL,
    scope TEXT NOT NULL,
    tenant_id TEXT,
    source_kind TEXT NOT NULL,
    status TEXT NOT NULL,
    searchable BOOLEAN NOT NULL,
    embedding vector(384) NOT NULL,
    PRIMARY KEY (chunk_id, index_version)
);

CREATE TABLE IF NOT EXISTS memory_facts (
    namespace TEXT NOT NULL,
    user_id TEXT NOT NULL,
    memory_key TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    value TEXT NOT NULL,
    version INTEGER NOT NULL,
    deleted BOOLEAN NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (namespace, user_id, memory_key)
);

CREATE TABLE IF NOT EXISTS memory_vectors (
    namespace TEXT NOT NULL,
    user_id TEXT NOT NULL,
    memory_key TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    value TEXT NOT NULL,
    embedding vector(384) NOT NULL,
    PRIMARY KEY (namespace, user_id, memory_key, version)
);

CREATE TABLE IF NOT EXISTS dialogs (
    dialog_id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    UNIQUE (namespace, user_id, session_id)
);

CREATE TABLE IF NOT EXISTS messages (
    message_id TEXT PRIMARY KEY,
    dialog_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL,
    request_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS requests (
    request_id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    body_hash TEXT NOT NULL,
    idempotency_key TEXT,
    state TEXT NOT NULL,
    reason TEXT,
    answer TEXT,
    config_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    index_version TEXT NOT NULL,
    tool_schema_version TEXT NOT NULL,
    corpus_version TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    trace_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS idempotency (
    namespace TEXT NOT NULL,
    user_id TEXT NOT NULL,
    idem_key TEXT NOT NULL,
    body_hash TEXT NOT NULL,
    request_id TEXT NOT NULL,
    PRIMARY KEY (namespace, user_id, idem_key)
);

CREATE TABLE IF NOT EXISTS proposals (
    proposal_id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    service_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    description TEXT NOT NULL,
    priority TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    ticket_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_logs (
    log_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    args_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    ok BOOLEAN NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS domain_accounts (
    namespace TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    name TEXT NOT NULL,
    plan TEXT NOT NULL,
    region TEXT NOT NULL,
    storage_used_gib INTEGER NOT NULL,
    storage_limit_gib INTEGER NOT NULL,
    PRIMARY KEY (namespace, tenant_id)
);

CREATE TABLE IF NOT EXISTS domain_statuses (
    namespace TEXT NOT NULL,
    service_id TEXT NOT NULL,
    region TEXT NOT NULL,
    status TEXT NOT NULL,
    incident_id TEXT,
    description TEXT NOT NULL,
    PRIMARY KEY (namespace, service_id, region)
);

CREATE TABLE IF NOT EXISTS domain_tickets (
    namespace TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    service_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    description TEXT NOT NULL,
    priority TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (namespace, ticket_id)
);

CREATE TABLE IF NOT EXISTS domain_idempotency (
    namespace TEXT NOT NULL,
    user_id TEXT NOT NULL,
    idem_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    PRIMARY KEY (namespace, user_id, idem_key)
);