# Apache Ossie reference files

Copied without changes from https://github.com/apache/ossie at commit
`e4f545a4fd6aef1a98a8438c22e550d67a992e06` (2026-11-16).

- `ossie-schema.json`: `core-spec/ossie-schema.json`, version `0.3.0.dev0`.
- `loading.py`: `python/src/ossie/_loading.py` (duplicate-key-safe YAML/JSON loaders).
- `LICENSE` and `NOTICE`: original upstream notices.

These files validate the interchange format; they do not implement an Ossie query engine.
The development specification is mutable, so update the commit and regression tests together.
