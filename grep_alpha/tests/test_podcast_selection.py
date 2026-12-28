from datetime import datetime, timedelta, timezone

import pytest

from update_pipeline.scripts.fetch_podcast import PodcastAudioError, PodcastEpisode
from update_pipeline.scripts.podcast_selection import verify_selection
from update_pipeline.scripts import podcast_stage


NOW = datetime(2026, 12, 28, 11, tzinfo=timezone.utc)


def feed(*days):
    return {'episodes': [PodcastEpisode(str(n), str(n), str(n), NOW - timedelta(days=age), '', '')
                         for n, age in enumerate(days)]}


def test_seven_day_selection_is_not_capped():
    source = feed(1, 2, 3, 4, 5, 7, 8)
    ids = ['0', '1', '2', '3', '4', '5']
    assert len(verify_selection(source, NOW, {'days': 7, 'ids': ids})['episodes']) == 6
    with pytest.raises(ValueError, match='differs'):
        verify_selection(source, NOW, {'days': 7, 'ids': ids[:-1]})


def test_widening_is_required_and_newest_five_are_verified():
    source = feed(1, 2, 3, 8, 9, 10)
    ids = ['0', '1', '2', '3', '4']
    assert len(verify_selection(source, NOW, {'days': 14, 'ids': ids})['episodes']) == 5
    with pytest.raises(ValueError, match='window'):
        verify_selection(source, NOW, {'days': 7, 'ids': ids[:3]})
    with pytest.raises(ValueError, match='differs'):
        verify_selection(source, NOW, {'days': 14, 'ids': ids[::-1]})


def test_stage_reports_partial_without_inventing_coverage(tmp_path, monkeypatch):
    def process(episodes, **kwargs):
        episode, = episodes
        if episode.episode_id == '0':
            raise PodcastAudioError(failure_category='EMPTY_AUDIO_PAYLOAD', detail='no audio')
        return {'episodes': [{'episode_id': episode.episode_id, 'transcript_path': '/episode.txt'}]}

    monkeypatch.setattr(podcast_stage.fetch_podcast, 'process_podcast_episodes', process)
    root = tmp_path / 'stage'
    result = podcast_stage.transcribe_selected(feed=feed(1, 2), anchor=NOW,
                                                response={'days': 14, 'ids': ['0', '1']},
                                                root=root, run_id='proof', transcriber=object())
    assert result['status'] == 'PARTIAL'
    assert [v['video_id'] for v in result['videos']] == ['1']
    assert [e['id'] for e in result['failed']] == ['0']
    assert (root / 'manifest.json').is_file()

    root = tmp_path / 'failed'
    with pytest.raises(ValueError, match='all selected episodes failed'):
        podcast_stage.transcribe_selected(feed=feed(1), anchor=NOW,
                                          response={'days': 14, 'ids': ['0']},
                                          root=root, run_id='proof', transcriber=object())
    assert not (root / 'manifest.json').exists()
    assert (root / 'failure.json').is_file()
