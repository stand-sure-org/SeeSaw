"""The SeeSaw Capture app bundle's entry package (Briefcase needs one named after the app).

It only runs ``seesaw capture --wait-for-nats``; everything else lives in ``seesaw``."""

ARGV = ("capture", "--wait-for-nats")
"""Fixed: the LaunchAgent passes no arguments, and Finder-era ``-psn_`` arguments must never
reach the CLI. The config comes from the default path (``capture.toml``)."""
