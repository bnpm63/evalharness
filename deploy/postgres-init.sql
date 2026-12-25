-- Runs once, when the Postgres volume is first created.
-- A separate database for the test suite, so tests that drop and recreate tables can
-- never touch the real results in `harness`.
CREATE DATABASE harness_test OWNER harness;
