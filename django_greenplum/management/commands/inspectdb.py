"""
Custom ``inspectdb`` management command for Greenplum.

Extends Django's built-in ``inspectdb`` to emit a ``greenplum_partition``
class attribute whenever the introspected table is a Greenplum-partitioned
table.

To activate this command, add the Greenplum app to ``INSTALLED_APPS``::

    INSTALLED_APPS = [
        ...
        'django_greenplum',
    ]

Then run normally::

    python manage.py inspectdb [table ...]
"""

import re

from django.core.management.commands.inspectdb import Command as BaseCommand
from django.db import connections

# Matches lines like:  class Orders(models.Model):
_CLASS_RE = re.compile(r'^class (\w+)\(models\.Model\):$')

# Matches the Meta inner-class line (4-space indent)
_META_RE = re.compile(r'^    class Meta:$')

# Matches the imports line we add after
_MODELS_IMPORT_RE = re.compile(r'^from django\.db import models$')


def _table2model(table_name):
    """Mirror Django's own table-name → model-class-name conversion."""
    return re.sub(r'[^a-zA-Z0-9]', '', table_name.title())


def _partition_attr_lines(info):
    """
    Yield code lines for the ``greenplum_partition = …`` class attribute.
    Lines are already indented with 4 spaces (model body level).
    """
    if info['type'] == 'range':
        if 'every' in info:
            yield "    greenplum_partition = RangePartition("
            yield "        column=%r," % info['column']
            yield "        start=%r," % info['start']
            yield "        end=%r," % info['end']
            yield "        every=%r," % (info['every'],)
            if not info.get('start_inclusive', True):
                yield "        start_inclusive=False,"
            if not info.get('end_exclusive', True):
                yield "        end_exclusive=False,"
            if info.get('default_partition'):
                yield "        default_partition=%r," % info['default_partition']
            yield "    )"
        elif info.get('partitions'):
            yield "    greenplum_partition = RangePartition("
            yield "        column=%r," % info['column']
            yield "        partitions=["
            for name, start, end in info['partitions']:
                yield "            (%r, %r, %r)," % (name, start, end)
            yield "        ],"
            if not info.get('start_inclusive', True):
                yield "        start_inclusive=False,"
            if not info.get('end_exclusive', True):
                yield "        end_exclusive=False,"
            if info.get('default_partition'):
                yield "        default_partition=%r," % info['default_partition']
            yield "    )"

    elif info['type'] == 'list' and info.get('partitions'):
        yield "    greenplum_partition = ListPartition("
        yield "        column=%r," % info['column']
        yield "        partitions=["
        for name, values in info['partitions']:
            yield "            (%r, %r)," % (name, values)
        yield "        ],"
        if info.get('default_partition'):
            yield "        default_partition=%r," % info['default_partition']
        yield "    )"


class Command(BaseCommand):
    """
    Greenplum-aware ``inspectdb``.

    Identical to Django's ``inspectdb`` but injects a ``greenplum_partition``
    class attribute (and the necessary import) whenever a table carries a
    Greenplum partition definition.
    """

    def handle_inspection(self, options):
        connection = connections[options['database']]

        # ------------------------------------------------------------------
        # Pre-collect partition info for every visible table so we don't
        # need to open extra cursors while iterating the generator below.
        # ------------------------------------------------------------------
        partition_by_class = {}
        explicit_tables = options.get('table') or []
        if explicit_tables:
            candidate_names = list(explicit_tables)
        else:
            try:
                with connection.cursor() as cursor:
                    tables = connection.introspection.get_table_list(cursor)
            except Exception:
                # If we cannot even list the tables (e.g. not connected), fall back
                # to the standard command without injecting anything.
                yield from super().handle_inspection(options)
                return
            candidate_names = [
                table_info.name for table_info in tables if table_info.type == 't'
            ]

        with connection.cursor() as cursor:
            for table_name in candidate_names:
                # Collect partition info per-table so that a single problematic
                # table (an unusual partition definition, a catalog query that
                # errors, …) only skips *that* table instead of discarding the
                # partition metadata for every table and silently emitting plain
                # models — which is what made ``inspectdb`` "sometimes" drop the
                # ``greenplum_partition`` attribute.
                try:
                    info = connection.introspection.get_partition_info(
                        cursor, table_name
                    )
                except Exception:
                    info = None
                if info:
                    attr_lines = list(_partition_attr_lines(info))
                    if attr_lines:
                        partition_by_class[_table2model(table_name)] = attr_lines

        # Determine whether we actually need partition imports
        needs_import = bool(partition_by_class)

        current_class  = None
        import_emitted = False

        for line in super().handle_inspection(options):

            # ---- inject "from django_greenplum.partition import …" -----------
            if needs_import and not import_emitted and _MODELS_IMPORT_RE.match(line):
                yield line
                yield 'from django_greenplum.partition import RangePartition, ListPartition'
                import_emitted = True
                continue

            # ---- track which model class we are currently inside -----------
            m = _CLASS_RE.match(line)
            if m:
                current_class = m.group(1)

            # ---- inject partition attribute just before "class Meta:" ------
            if current_class in partition_by_class and _META_RE.match(line):
                yield from partition_by_class[current_class]
                yield ''
                # Don't inject again if the same class appears twice
                del partition_by_class[current_class]
                current_class = None

            yield line
