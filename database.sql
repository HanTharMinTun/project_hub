
-- =====================================================
-- UNIVERSITY PROJECT HUB
-- PostgreSQL Database Schema
-- =====================================================

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- =====================================================
-- 1. USERS
-- Admin and Student accounts
-- =====================================================

CREATE TABLE users (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    username VARCHAR(50) NOT NULL UNIQUE,
    email VARCHAR(255) NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,

    full_name VARCHAR(150) NOT NULL,

    role VARCHAR(20) NOT NULL
        CHECK (role IN ('ADMIN', 'STUDENT')),

    is_active BOOLEAN NOT NULL DEFAULT TRUE,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- =====================================================
-- 2. SERVERS
-- Docker Engine and Proxmox servers
-- =====================================================

CREATE TABLE servers (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    name VARCHAR(100) NOT NULL,
    provider_type VARCHAR(20) NOT NULL
        CHECK (provider_type IN ('DOCKER', 'PROXMOX')),

    host VARCHAR(255) NOT NULL,
    port INTEGER NOT NULL,

    status VARCHAR(20) NOT NULL DEFAULT 'OFFLINE'
        CHECK (status IN (
            'ONLINE',
            'OFFLINE',
            'MAINTENANCE'
        )),

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    UNIQUE (name, provider_type),
    CHECK (port BETWEEN 1 AND 65535)
);


-- =====================================================
-- 3. INSTANCE SPECS
-- Available resource specifications
-- =====================================================

CREATE TABLE instance_specs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    name VARCHAR(100) NOT NULL UNIQUE,

    instance_type VARCHAR(20) NOT NULL
        CHECK (instance_type IN ('CONTAINER', 'VM')),

    cpu_cores INTEGER NOT NULL,
    memory_mb INTEGER NOT NULL,
    storage_gb INTEGER NOT NULL,

    description TEXT,

    is_active BOOLEAN NOT NULL DEFAULT TRUE,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CHECK (cpu_cores > 0),
    CHECK (memory_mb > 0),
    CHECK (storage_gb > 0)
);


-- =====================================================
-- 4. INSTANCE REQUESTS
-- Student requests and admin approval
-- =====================================================

CREATE TABLE instance_requests (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    user_id UUID NOT NULL
        REFERENCES users(id) ON DELETE RESTRICT,

    spec_id UUID NOT NULL
        REFERENCES instance_specs(id) ON DELETE RESTRICT,

    name VARCHAR(100) NOT NULL,
    purpose TEXT,

    status VARCHAR(30) NOT NULL DEFAULT 'PENDING'
        CHECK (status IN (
            'PENDING',
            'APPROVED',
            'REJECTED',
            'PROVISIONING',
            'COMPLETED',
            'FAILED',
            'CANCELLED'
        )),

    reviewed_by UUID
        REFERENCES users(id) ON DELETE RESTRICT,

    reviewed_at TIMESTAMPTZ,
    rejection_reason TEXT,

    -- Snapshot of requested specifications
    spec_snapshot JSONB NOT NULL DEFAULT '{}'::JSONB,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- =====================================================
-- 5. REQUEST EVENTS
-- Request status history
-- =====================================================

CREATE TABLE request_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    request_id UUID NOT NULL
        REFERENCES instance_requests(id) ON DELETE RESTRICT,

    actor_id UUID
        REFERENCES users(id) ON DELETE SET NULL,

    old_status VARCHAR(30),
    new_status VARCHAR(30) NOT NULL,

    comment TEXT,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- =====================================================
-- 6. PROVISIONING JOBS
-- Automated Docker / Proxmox operations
-- =====================================================

CREATE TABLE provisioning_jobs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    request_id UUID
        REFERENCES instance_requests(id) ON DELETE RESTRICT,

    server_id UUID NOT NULL
        REFERENCES servers(id) ON DELETE RESTRICT,

    operation VARCHAR(30) NOT NULL
        CHECK (operation IN ('CREATE', 'DELETE')),

    status VARCHAR(30) NOT NULL DEFAULT 'QUEUED'
        CHECK (status IN (
            'QUEUED',
            'RUNNING',
            'SUCCESS',
            'FAILED',
            'CANCELLED'
        )),

    provider_job_id VARCHAR(255),

    error_message TEXT,

    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CHECK (
        completed_at IS NULL
        OR started_at IS NULL
        OR completed_at >= started_at
    )
);


-- =====================================================
-- 7. INSTANCES
-- Actual deployed Docker containers and Proxmox VMs
-- =====================================================

CREATE TABLE instances (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    request_id UUID NOT NULL UNIQUE
        REFERENCES instance_requests(id) ON DELETE RESTRICT,

    user_id UUID NOT NULL
        REFERENCES users(id) ON DELETE RESTRICT,

    server_id UUID NOT NULL
        REFERENCES servers(id) ON DELETE RESTRICT,

    spec_id UUID NOT NULL
        REFERENCES instance_specs(id) ON DELETE RESTRICT,

    name VARCHAR(100) NOT NULL,

    instance_type VARCHAR(20) NOT NULL
        CHECK (instance_type IN ('CONTAINER', 'VM')),

    -- Docker container ID or Proxmox VMID
    provider_instance_id VARCHAR(255) NOT NULL,

    ip_address VARCHAR(45),

    status VARCHAR(30) NOT NULL DEFAULT 'CREATING'
        CHECK (status IN (
            'CREATING',
            'RUNNING',
            'STOPPED',
            'ERROR',
            'DELETING',
            'DELETED'
        )),

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deleted_at TIMESTAMPTZ,

    UNIQUE (server_id, provider_instance_id),

    CHECK (
        (status = 'DELETED' AND deleted_at IS NOT NULL)
        OR
        (status <> 'DELETED' AND deleted_at IS NULL)
    )
);


-- =====================================================
-- 8. AUDIT LOGS
-- Administrative and system activity history
-- =====================================================

CREATE TABLE audit_logs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    actor_id UUID
        REFERENCES users(id) ON DELETE SET NULL,

    action VARCHAR(100) NOT NULL,

    entity_type VARCHAR(50),
    entity_id UUID,

    details JSONB NOT NULL DEFAULT '{}'::JSONB,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- =====================================================
-- INDEXES
-- =====================================================

-- Users
CREATE INDEX idx_users_role
    ON users(role);

-- Servers
CREATE INDEX idx_servers_provider
    ON servers(provider_type);

CREATE INDEX idx_servers_status
    ON servers(status);

-- Instance specs
CREATE INDEX idx_instance_specs_type
    ON instance_specs(instance_type);

-- Instance requests
CREATE INDEX idx_requests_user
    ON instance_requests(user_id);

CREATE INDEX idx_requests_status
    ON instance_requests(status);

CREATE INDEX idx_requests_created
    ON instance_requests(created_at DESC);

CREATE INDEX idx_requests_reviewer
    ON instance_requests(reviewed_by);

-- Request events
CREATE INDEX idx_request_events_request
    ON request_events(request_id, created_at);

-- Provisioning jobs
CREATE INDEX idx_jobs_status
    ON provisioning_jobs(status);

CREATE INDEX idx_jobs_request
    ON provisioning_jobs(request_id);

CREATE INDEX idx_jobs_server
    ON provisioning_jobs(server_id);

-- Instances
CREATE INDEX idx_instances_user
    ON instances(user_id);

CREATE INDEX idx_instances_server
    ON instances(server_id);

CREATE INDEX idx_instances_status
    ON instances(status);

-- Audit logs
CREATE INDEX idx_audit_actor
    ON audit_logs(actor_id);

CREATE INDEX idx_audit_entity
    ON audit_logs(entity_type, entity_id);

CREATE INDEX idx_audit_created
    ON audit_logs(created_at DESC);


-- =====================================================
-- END OF SCHEMA
-- =====================================================
