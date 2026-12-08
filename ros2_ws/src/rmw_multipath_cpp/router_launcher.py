#!/usr/bin/env python3
"""`ros2 run` entry point; the implementation lives in the Python package."""
from multipath.launcher import main

raise SystemExit(main(["run", *(__import__("sys").argv[1:])]))
