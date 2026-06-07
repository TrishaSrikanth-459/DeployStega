# Contributing

This repository is maintained as a research artifact. Contributions should preserve reproducibility and research validity.

## Guidelines

- Keep generated scratch outputs, raw logs, model pickles, and local credentials out of version control.
- Do not tune code against held-out or final evaluation text.
- Add or update tests when changing dataset conversion, feature extraction, or evaluation behavior.
- Prefer small, documented changes over broad rewrites.
- Keep public benchmark labels, filenames, receiver metadata, and source/debug fields out of detector features.

## Useful Checks

```bash
python3 -m unittest discover tests
PYTHONPATH=. python3 tests/test_behavioral_feature_extractors.py
```
