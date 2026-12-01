#!/usr/bin/env python3
"""Validate externally extracted, source-backed JSON and format merger input."""
import argparse
import datetime
import json
import re
from pathlib import Path

import yaml


def _keys(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError('Invalid object keys')


def validate_and_format_watchlist(payload, manifest, tags_file):
    _keys(payload, ('run_id', 'videos_reviewed', 'tickers'))
    if not isinstance(manifest, dict) or not isinstance(manifest.get('run_id'), str) or not manifest['run_id']:
        raise ValueError('Invalid manifest run ID')
    if payload['run_id'] != manifest['run_id']:
        raise ValueError('Run ID mismatch')
    videos = manifest.get('videos')
    if not isinstance(videos, list):
        raise ValueError('Invalid manifest videos')
    transcripts = {}
    for video in videos:
        if not isinstance(video, dict) or not isinstance(video.get('video_id'), str) or not re.fullmatch(r'[A-Za-z0-9_-]{11}', video['video_id']):
            raise ValueError('Invalid manifest video')
        vid = video['video_id']
        if vid in transcripts or not isinstance(video.get('transcript_path'), str):
            raise ValueError('Duplicate video or missing transcript')
        transcripts[vid] = Path(video['transcript_path']).read_text(encoding='utf-8')
        if not transcripts[vid].strip():
            raise ValueError('Empty transcript')
    reviewed = payload['videos_reviewed']
    if not isinstance(reviewed, list) or any(not isinstance(v, str) for v in reviewed) or len(set(reviewed)) != len(reviewed) or set(reviewed) != set(transcripts):
        raise ValueError('Incomplete reviewed videos')
    allowed, tier3 = set(), set()
    in_tier3 = False
    for line in Path(tags_file).read_text(encoding='utf-8').splitlines():
        if line.startswith('## '):
            in_tier3 = line.startswith('## Tier 3')
        elif ' - ' in line and not line.startswith('#'):
            tag = line.split(' - ', 1)[0].strip()
            allowed.add(tag)
            if in_tier3:
                tier3.add(tag)
    if not allowed or not tier3:
        raise ValueError('Invalid taxonomy')
    tickers = payload['tickers']
    if not isinstance(tickers, list) or (transcripts and not tickers):
        raise ValueError('Empty or invalid extraction')
    today = datetime.date.today().isoformat()
    result, seen = [], set()
    for item in tickers:
        _keys(item, ('symbol', 'tags', 'thesis', 'evidence'))
        symbol, tags, thesis, evidence = (item[k] for k in ('symbol', 'tags', 'thesis', 'evidence'))
        if not isinstance(symbol, str) or not re.fullmatch(r'[A-Z]+(?:[.-][A-Z]+)?', symbol) or symbol in seen:
            raise ValueError('Invalid or duplicate symbol')
        seen.add(symbol)
        if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags) or not 1 <= len(tags) <= 5 or len(set(tags)) != len(tags) or not set(tags) <= allowed or len(set(tags) & tier3) > 1 or ('Unknown_Sector' in tags and len(tags) != 1):
            raise ValueError('Invalid tags')
        if not isinstance(thesis, str) or not isinstance(evidence, list) or not evidence:
            raise ValueError('Invalid thesis or evidence')
        for source in evidence:
            _keys(source, ('video_id', 'quote'))
            vid, quote = source['video_id'], source['quote']
            if not isinstance(vid, str) or vid not in transcripts or not isinstance(quote, str) or not quote.strip() or quote not in transcripts[vid]:
                raise ValueError('Unverified source quote')
        result.append({'symbol': symbol, 'status': 'watching', 'target_entry': None,
                       'thesis': thesis, 'tags': ', '.join(tags), 'date': today})
    result.sort(key=lambda ticker: ticker['symbol'])
    return {'name': 'ibd top 50', 'updated': today, 'tickers': result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('input-json', 'manifest', 'tags-file', 'out'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args()
    payload = json.loads(Path(args.input_json).read_text(encoding='utf-8'))
    manifest = json.loads(Path(args.manifest).read_text(encoding='utf-8'))
    formatted = validate_and_format_watchlist(payload, manifest, args.tags_file)
    Path(args.out).write_text(yaml.safe_dump(formatted, sort_keys=False), encoding='utf-8')


if __name__ == '__main__':
    main()
