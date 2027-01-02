"""Retired compatibility entry point; no legacy relief or provider calls."""
from scripts.publish_controlled_fallback_guarded import main

if __name__ == "__main__":
    raise SystemExit(main())
