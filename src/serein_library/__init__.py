"""Authored companion materials in the same database as Serein events."""

import os


LIBRARY_TOOLS = frozenset({
    'list_materials', 'search_library', 'open_memory_source', 'write_information_card',
    'write_long_term_reference', 'update_long_term_reference',
})


def library_enabled(settings):
    return settings.writable and os.environ.get('SEREIN_COMPANION_LIBRARY', '1') == '1'
