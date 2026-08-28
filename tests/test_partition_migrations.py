"""
Unit tests for makemigrations detecting Greenplum partition changes.

These tests do NOT require a database connection: they exercise the migration
serialization (``deconstruct``), value equality of the partition descriptors,
and the migration autodetector wiring installed by
``django_greenplum.partition.install_partition_migration_support`` (called from
``GreenplumConfig.ready``).
"""
from django.db import models
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.questioner import NonInteractiveMigrationQuestioner
from django.db.migrations.state import ModelState, ProjectState
from django.utils.module_loading import import_string

from django_greenplum.partition import (
    ListPartition,
    RangePartition,
    get_partition,
    install_partition_migration_support,
)

# Idempotent — normally already done by GreenplumConfig.ready(), but make the
# module self-sufficient when run in isolation.
install_partition_migration_support()


def _reconstruct(partition):
    """Round-trip a partition through its deconstruct() output."""
    path, args, kwargs = partition.deconstruct()
    cls = import_string(path)
    return cls(*args, **kwargs)


# ---------------------------------------------------------------------------
# deconstruct() round-trip + value equality
# ---------------------------------------------------------------------------

class TestDeconstructRoundTrip:
    def test_range_every_round_trip(self):
        p = RangePartition(column='order_date', start='2020-01-01',
                           end='2026-01-01', every='1 month',
                           default_partition='fall_back')
        assert _reconstruct(p) == p

    def test_range_manual_round_trip(self):
        p = RangePartition(column='event_date', partitions=[
            ('p2023', '2023-01-01', '2024-01-01'),
            ('p2024', '2024-01-01', '2025-01-01'),
        ])
        assert _reconstruct(p) == p

    def test_list_round_trip(self):
        p = ListPartition(column='region', partitions=[
            ('north', ['north', 'northeast']),
            ('other', ['west', 'east']),
        ], default_partition='rest')
        assert _reconstruct(p) == p

    def test_deconstruct_path_is_importable(self):
        for p in (
            RangePartition(column='d', start=0, end=10, every=1),
            ListPartition(column='r', partitions=[('a', ['a'])]),
        ):
            path, _, _ = p.deconstruct()
            assert import_string(path) is type(p)


class TestPartitionEquality:
    def test_equal_when_same_definition(self):
        a = ListPartition(column='region', partitions=[('n', ['north'])])
        b = ListPartition(column='region', partitions=[('n', ['north'])])
        assert a == b
        assert hash(a) == hash(b)

    def test_not_equal_when_values_differ(self):
        a = ListPartition(column='region', partitions=[('n', ['north'])])
        b = ListPartition(column='region', partitions=[('n', ['north', 'ne'])])
        assert a != b

    def test_not_equal_across_types(self):
        a = RangePartition(column='d', start=0, end=10, every=1)
        b = ListPartition(column='d', partitions=[('a', [0])])
        assert a != b

    def test_range_bounds_affect_equality(self):
        a = RangePartition(column='d', start=0, end=10, every=1)
        b = RangePartition(column='d', start=0, end=10, every=1,
                          start_inclusive=False)
        assert a != b


# ---------------------------------------------------------------------------
# The option is captured from live models (lifted into Meta options)
# ---------------------------------------------------------------------------

class TestOptionCapturedFromModel:
    def test_from_model_exposes_partition_option(self):
        from testapp.models import Sales
        state = ModelState.from_model(Sales)
        assert 'greenplum_partition' in state.options
        assert state.options['greenplum_partition'] == Sales.greenplum_partition

    def test_get_partition_reads_live_model(self):
        from testapp.models import Orders
        assert get_partition(Orders) == Orders.greenplum_partition


# ---------------------------------------------------------------------------
# Autodetector detects add / change / remove
# ---------------------------------------------------------------------------

def _operations(old_options, new_options):
    """Run the autodetector on a single model differing only by options."""
    fields = [('id', models.AutoField(primary_key=True)),
              ('region', models.CharField(max_length=20))]

    def _state(options):
        project = ProjectState()
        project.add_model(ModelState('testapp', 'Widget', list(fields),
                                     options=dict(options)))
        return project

    autodetector = MigrationAutodetector(
        _state(old_options), _state(new_options),
        NonInteractiveMigrationQuestioner(specified_apps=set()),
    )
    changes = autodetector._detect_changes()
    migrations = changes.get('testapp', [])
    ops = []
    for migration in migrations:
        ops.extend(migration.operations)
    return ops


PART_A = ListPartition(column='region', partitions=[('north', ['north'])])
PART_B = ListPartition(column='region',
                       partitions=[('north', ['north', 'northeast'])])


class TestAutodetectorDetectsPartitionChanges:
    def test_adding_partition_is_detected(self):
        ops = _operations({}, {'greenplum_partition': PART_A})
        assert len(ops) == 1
        assert ops[0].__class__.__name__ == 'AlterModelOptions'
        assert ops[0].options.get('greenplum_partition') == PART_A

    def test_changing_partition_is_detected(self):
        ops = _operations({'greenplum_partition': PART_A},
                          {'greenplum_partition': PART_B})
        assert len(ops) == 1
        assert ops[0].__class__.__name__ == 'AlterModelOptions'
        assert ops[0].options.get('greenplum_partition') == PART_B

    def test_removing_partition_is_detected(self):
        ops = _operations({'greenplum_partition': PART_A}, {})
        assert len(ops) == 1
        assert ops[0].__class__.__name__ == 'AlterModelOptions'
        assert 'greenplum_partition' not in ops[0].options

    def test_identical_partition_yields_no_change(self):
        ops = _operations({'greenplum_partition': PART_A},
                          {'greenplum_partition': ListPartition(
                              column='region', partitions=[('north', ['north'])])})
        assert ops == []
