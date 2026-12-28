"""Transcribe a verified selection in a fresh private directory, before AGY extraction."""
import json
from pathlib import Path

from . import fetch_podcast
from .podcast_selection import verify_selection


# Unsafe inputs, model/runtime errors and unexpected failures remain fatal.
SOURCE_FAILURES = {'AUDIO_FETCH_FAILED', 'EMPTY_AUDIO_PAYLOAD', 'TRUNCATED_AUDIO_PAYLOAD',
                   'INVALID_AUDIO_CONTENT_TYPE', 'EMPTY_TRANSCRIPT'}


def transcribe_selected(*, feed, anchor, response, root, run_id, transcriber):
    selected = verify_selection(feed, anchor, response)['episodes']
    root = Path(root)
    root.mkdir(mode=0o700)
    videos, failed = [], []
    for index, ep in enumerate(selected):
        folder = root / str(index)
        folder.mkdir(mode=0o700)
        try:
            result = fetch_podcast.process_podcast_episodes(
                [ep], output_path=folder / 'input.txt', manifest_path=folder / 'episode.json',
                run_id=run_id, transcriber=transcriber,
            )
        except fetch_podcast.PodcastExtractionError as exc:
            if exc.failure_category not in SOURCE_FAILURES:
                raise
            failed.append({'id': ep.episode_id, 'title': ep.title, 'reason': exc.failure_category})
            continue
        item, = result['episodes']
        if item['episode_id'] != ep.episode_id:
            raise ValueError('transcription did not match selected episode')
        videos.append({'video_id': ep.episode_id, 'transcript_path': item['transcript_path']})
    if len(videos) + len(failed) != len(selected):
        raise ValueError('incomplete episode accounting')
    receipt = {'run_id': run_id, 'days': response['days'], 'selected': response['ids'],
               'videos': videos, 'failed': failed, 'status': (
                   'EMPTY' if not selected else 'FAILED' if not videos else 'PARTIAL' if failed else 'COMPLETE')}
    name = 'failure.json' if receipt['status'] == 'FAILED' else 'manifest.json'
    (root / name).write_text(json.dumps(receipt), encoding='utf-8')
    if receipt['status'] == 'FAILED':
        raise ValueError('all selected episodes failed; see failure.json')
    return receipt
