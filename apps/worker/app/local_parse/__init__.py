"""Parse a file on the user's computer, one progressive stage per run.

Hipo runs ``python -m app.local_parse <stage> ...`` as a child process. Each
stage calls the cloud's parse functions with the cloud's settings and writes
the cloud's result files into a folder; only the bookkeeping around them
(claims, stage state, storage, publication) is replaced by that folder and
its ``progress.json``. Nothing here opens a database, Redis, a queue or a
storage service.
"""
