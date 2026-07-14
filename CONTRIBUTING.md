# Contributing

Farcaster Ark requires Python 3.10 or newer and has no runtime Python
dependencies.

Run the local checks before submitting a change:

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile farcaster_ark/*.py bin/backup_farcaster.py
sh -n scripts/monthly-backup.sh
python3 -m build
```

Tests must not call the live Neynar API or download internet media. Use mocked
responses and never commit API keys or generated archives.
