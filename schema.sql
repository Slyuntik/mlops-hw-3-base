CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS docs (
  id text, version int, chunk int, scope text, tenant text, kind text,
  body text, embedding vector(384), PRIMARY KEY(id, version, chunk)
);
CREATE TABLE IF NOT EXISTS memories (
  owner text, name text, version int, value text, PRIMARY KEY(owner,name)
);
CREATE TABLE IF NOT EXISTS embeddings (
  owner text, name text, version int, embedding vector(384), PRIMARY KEY(owner,name)
);
CREATE TABLE IF NOT EXISTS requests (
  id uuid PRIMARY KEY, owner text, session text, key text, payload jsonb,
  state text, answer text, trace jsonb, started timestamptz DEFAULT now(),
  UNIQUE(owner,key)
);
CREATE TABLE IF NOT EXISTS proposals (
  id uuid PRIMARY KEY, owner text, session text, body jsonb, active boolean DEFAULT true
);
CREATE TABLE IF NOT EXISTS tickets (
  space text, id text, body jsonb, PRIMARY KEY(space,id)
);
