"""`python -m multipath` exposes the same small interface as `rmw-multipath`."""
from .launcher import main


if __name__ == "__main__":
    raise SystemExit(main())
