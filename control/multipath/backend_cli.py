"""Root-only entry point for a pre-enrolled OMR backend."""
import argparse

from .backend import Backend


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", required=True)
    parser.add_argument("--socket", required=True)
    arguments = parser.parse_args(argv)
    Backend(arguments.profile).serve(arguments.socket)


if __name__ == "__main__":
    main()
