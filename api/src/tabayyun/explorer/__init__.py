"""Explorer (spec 093, ADR-0040): one SQL query over series of the Parquet cache.

`runner` is the api's side: it writes the tables, starts `child` as a process of its own and
kills it at the timeout. `child` is what runs the SQL, in DataFusion, with nothing but the
tables. This package imports neither, so that starting the child loads only what it names.
"""
