-- Runs once, when the Postgres volume is first created.
-- opspilot      : the application database (the API also runs CREATE EXTENSION at startup).
-- opspilot_test : a disposable database for `make test-postgres`; the test fixtures drop and rebuild its tables.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE DATABASE opspilot_test OWNER opspilot;
\connect opspilot_test
CREATE EXTENSION IF NOT EXISTS vector;
