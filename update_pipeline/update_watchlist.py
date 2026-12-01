#!/usr/bin/env python3
"""Merge an already validated extraction; acquisition is managed by Hermes."""
import argparse
import os
import subprocess
import sys

SCRIPTS_DIR = os.path.join(os.path.dirname(__file__), "scripts")
MERGE_SCRIPT = os.path.join(SCRIPTS_DIR, "merge_watchlists.py")


def run_step(cmd_args: list[str], step_name: str):
    result = subprocess.run(cmd_args)
    if result.returncode:
        sys.exit(result.returncode)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--extracted', help='Validated extraction YAML')
    parser.add_argument('--url', '--urls', help='Legacy automatic acquisition (unsupported)')
    parser.add_argument('--auto-ibd', action='store_true', help='Legacy automatic acquisition (unsupported)')
    parser.add_argument('--days', type=int, default=7)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--flipcharts-path')
    parser.add_argument('--grep-alpha-path')
    parser.add_argument('--backups-dir')
    args = parser.parse_args()
    if not args.extracted or args.url or args.auto_ibd:
        parser.error('Supply --extracted validated YAML via the Hermes workflow; automatic acquisition is unavailable.')
    cmd = [sys.executable, MERGE_SCRIPT, '--extracted', args.extracted]
    for name in ('flipcharts_path', 'grep_alpha_path', 'backups_dir'):
        value = getattr(args, name)
        if value:
            cmd.extend(['--' + name.replace('_', '-'), value])
    if args.dry_run:
        cmd.append('--dry-run')
    run_step(cmd, 'Merge validated extraction')


if __name__ == '__main__':
    main()
