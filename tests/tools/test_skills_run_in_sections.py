"""Named run-in blocks remain addressable without broadening default skill reads."""
import json

import pytest

from tools.skills_tool_worker import present, select_content


GUIDE = ('---\nname: guide\n---\n# Guide\nIntro.\n## Usage\n'
         'Earlier instructions.\n\n**Card mechanics for this user**. Create linked cards.\n'
         'Keep every gate.\n\n**Other topic**: Unrelated instructions.\n'
         '## Rules\nNever skip review.\n')
BLOCK = '**Card mechanics for this user**. Create linked cards.\nKeep every gate.\n\n'


@pytest.mark.parametrize('section', ['Card mechanics', 'card MECHANICS FOR THIS USER'])
def test_real_run_in_shape_through_presentation(section):
    result = json.loads(present(json.dumps({'success': True, 'content': GUIDE}),
                                section=section, file_path=None))
    assert result['success'] is True
    assert result['content'] == BLOCK
    assert result['compact'] is False


def test_run_in_lookup_through_real_skill_view(tmp_path, monkeypatch):
    from tools import skills_tool as skills

    root = tmp_path / 'skills'
    folder = root / 'guide'
    folder.mkdir(parents=True)
    (folder / 'SKILL.md').write_text(GUIDE)
    monkeypatch.setattr(skills, 'skill_search_dirs', lambda: ([('local', root)], root))
    result = json.loads(skills.skill_view('guide', section='Card mechanics'))
    assert result['success'] is True
    assert result['content'] == BLOCK


def test_default_full_and_exact_heading_reads_are_unchanged():
    shown, titles = select_content(GUIDE)
    assert titles == ['Usage', 'Rules']
    assert 'Create linked cards.' not in shown
    assert select_content(GUIDE, '*') == (GUIDE, titles)
    assert select_content(GUIDE, 'Usage')[0].startswith('## Usage\nEarlier instructions.')
    source = GUIDE + '\n## Card mechanics\nExact heading wins.\n'
    assert select_content(source, 'Card mechanics')[0] == '## Card mechanics\nExact heading wins.\n'


@pytest.mark.parametrize('source', [
    '**Card mechanics one**. A\n\n**Card mechanics two**. B\n',
    '**Card mechanics**. A\n\n**Card mechanics**. B\n',
])
def test_ambiguous_run_in_labels_are_not_silently_combined(source):
    with pytest.raises(ValueError, match='Ambiguous section'):
        select_content(source, 'Card mechanics')


def test_exact_run_in_label_beats_a_longer_prefix():
    source = '**Card mechanics**. A\n\n**Card mechanics extended**. B\n'
    assert select_content(source, 'Card mechanics')[0] == '**Card mechanics**. A\n\n'


@pytest.mark.parametrize('hidden', [
    '---\n**Card mechanics**. hidden\n---\n',
    '```md\n**Card mechanics**. hidden\n```\n',
    '~~~~md\n```\n~~~\n**Card mechanics**. hidden\n~~~~\n',
    '> **Card mechanics**. hidden\n',
    '    **Card mechanics**. hidden\n',
    'Normal paragraph with **Card mechanics**. hidden\n',
    '**Card mechanics**Suffix is not a label.\n',
])
def test_examples_and_inline_emphasis_are_not_addressable(hidden):
    with pytest.raises(ValueError, match='Unknown section'):
        select_content(hidden + '\n## Real\nVisible.\n', 'Card mechanics')


@pytest.mark.parametrize('ending', ['### Nested\nNot part of block.\n',
                                    '**Next label**\nNot part of block.\n'])
def test_run_in_blocks_stop_at_any_next_heading_or_label(ending):
    source = '# Guide\n## Usage\n**Card mechanics**: Body.\n\n' + ending
    assert select_content(source, 'Card mechanics')[0] == '**Card mechanics**: Body.\n\n'


def test_prefix_requires_a_whole_word_and_unknown_stays_an_error():
    for section in ['Card mech', 'Missing']:
        with pytest.raises(ValueError, match='Unknown section'):
            select_content(GUIDE, section)
