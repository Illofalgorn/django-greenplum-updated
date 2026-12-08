"""
Greenplum partition definitions for Django models.

Usage — define a class-level attribute `greenplum_partition` on your model:

    from django_greenplum.partition import RangePartition, ListPartition

    class Orders(models.Model):
        order_date = models.DateField()

        greenplum_partition = RangePartition(
            column='order_date',
            start='2020-01-01',
            end='2026-01-01',
            every='1 month',        # automatic sub-partitions
        )

    class Sales(models.Model):
        region = models.CharField(max_length=20)

        greenplum_partition = ListPartition(
            column='region',
            partitions=[
                ('north', ['north', 'northeast']),
                ('south', ['south', 'southeast']),
            ],
            default_partition='other',   # fall-back partition
        )

Both ``RangePartition`` and ``ListPartition`` accept an optional
``default_partition`` argument.  It names a fall-back (``DEFAULT``) partition
that captures any rows whose partition key doesn't match any of the explicitly
defined ranges/values, e.g. ``DEFAULT PARTITION other``.

Migration support
-----------------
Both partition classes implement ``deconstruct()`` and value-based equality so
Django's ``makemigrations`` can serialize them into migration files and detect
changes.  The class-level ``greenplum_partition`` attribute is exposed to the
migration framework as a model *option* (see
``install_partition_migration_support`` below, wired up from ``apps.py``), which
lets ``makemigrations`` notice when a partition definition is added, changed or
removed.
"""

# Name under which the partition descriptor is registered as a model option so
# that Django's migration autodetector can track it.
PARTITION_OPTION = 'greenplum_partition'
from django.db import connections


def _freeze(value):
    """Return a hashable, order-preserving copy of *value* for comparisons."""
    if isinstance(value, dict):
        return tuple(sorted((k, _freeze(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    return value


class _PartitionBase:
    """Shared serialization / equality helpers for partition descriptors."""

    def __eq__(self, other):
        if not isinstance(other, self.__class__):
            return NotImplemented
        return _freeze(self.deconstruct()) == _freeze(other.deconstruct())

    def __ne__(self, other):
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __hash__(self):
        return hash(_freeze(self.deconstruct()))

    def __repr__(self):
        _, _, kwargs = self.deconstruct()
        args = ', '.join('%s=%r' % (k, v) for k, v in kwargs.items())
        return '%s(%s)' % (self.__class__.__name__, args)


class RangePartition(_PartitionBase):
    """
    Generates a Greenplum PARTITION BY RANGE clause.

    Automatic sub-partitions (using EVERY):
        RangePartition(
            column='created_at',
            start='2020-01-01',
            end='2026-01-01',
            every='1 month',   # string  → INTERVAL '1 month'
                               # integer → plain numeric step
        )

    Manual named sub-partitions:
        RangePartition(
            column='id',
            partitions=[
                ('p1', 1, 1000),
                ('p2', 1000, 2000),
            ],
        )

    Parameters
    ----------
    column : str
        Model field name to partition by.
    start : value, optional
        Inclusive start bound (required when *every* is given).
    end : value, optional
        Exclusive end bound (required when *every* is given).
    every : str | int | float, optional
        Step for automatic sub-partitions.
        A string (e.g. ``"1 month"``) is wrapped as ``INTERVAL '1 month'``.
        A number (e.g. ``10``) is used verbatim.
    partitions : list of (name, start, end), optional
        Explicit named sub-partitions.  Mutually exclusive with *every*.
    start_inclusive : bool
        Whether the start bound is INCLUSIVE (default True).
    end_exclusive : bool
        Whether the end bound is EXCLUSIVE (default True).
    default_partition : str, optional
        Name of a fall-back (``DEFAULT``) partition that captures any rows not
        matching the defined ranges.  Rendered as ``DEFAULT PARTITION <name>``.
    """

    def __init__(
            self,
            column,
            start=None,
            end=None,
            every=None,
            partitions=None,
            start_inclusive=True,
            end_exclusive=True,
            default_partition=None,
    ):
        if every is not None and partitions is not None:
            raise ValueError("Specify either 'every' or 'partitions', not both.")
        if every is not None and (start is None or end is None):
            raise ValueError("'start' and 'end' are required when 'every' is set.")
        if every is None and not partitions:
            raise ValueError("Either 'every' or 'partitions' must be provided.")

        self.column = column
        self.start = start
        self.end = end
        self.every = every
        self.partitions = partitions
        self.start_inclusive = start_inclusive
        self.end_exclusive = end_exclusive
        self.default_partition = default_partition

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _every_sql(every):
        if isinstance(every, (int, float)):
            return str(every)
        return "INTERVAL '%s'" % every

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def as_sql(self, schema_editor, model):
        """Return the PARTITION BY … clause to append to CREATE TABLE."""
        col = schema_editor.quote_name(self.column)
        start_kw = 'INCLUSIVE' if self.start_inclusive else 'EXCLUSIVE'
        end_kw = 'EXCLUSIVE' if self.end_exclusive else 'INCLUSIVE'

        if self.every is not None:
            start_val = schema_editor.quote_value(self.start)
            end_val = schema_editor.quote_value(self.end)
            every_sql = self._every_sql(self.every)
            default_sql = ''
            if self.default_partition is not None:
                default_sql = ', DEFAULT PARTITION %s' % schema_editor.quote_name(
                    self.default_partition
                )
            return (
                "PARTITION BY RANGE (%(col)s) "
                "(START (%(start)s) %(start_kw)s "
                "END (%(end)s) %(end_kw)s "
                "EVERY (%(every)s)%(default)s)"
            ) % {
                'col'     : col,
                'start'   : start_val,
                'start_kw': start_kw,
                'end'     : end_val,
                'end_kw'  : end_kw,
                'every'   : every_sql,
                'default' : default_sql,
            }

        # Manual named partitions
        parts = []
        for name, part_start, part_end in self.partitions:
            parts.append(
                "PARTITION %(name)s "
                "START (%(start)s) %(start_kw)s "
                "END (%(end)s) %(end_kw)s" % {
                    'name'    : schema_editor.quote_name(name),
                    'start'   : schema_editor.quote_value(part_start),
                    'start_kw': start_kw,
                    'end'     : schema_editor.quote_value(part_end),
                    'end_kw'  : end_kw,
                }
            )
        if self.default_partition is not None:
            parts.append(
                'DEFAULT PARTITION %s' % schema_editor.quote_name(
                    self.default_partition
                )
            )
        return "PARTITION BY RANGE (%(col)s) (\n    %(parts)s\n)" % {
            'col'  : col,
            'parts': ',\n    '.join(parts),
        }

    # ------------------------------------------------------------------
    # Migration serialization
    # ------------------------------------------------------------------

    def deconstruct(self):
        """Return ``(path, args, kwargs)`` for migration serialization."""
        kwargs = {'column': self.column}
        if self.start is not None:
            kwargs['start'] = self.start
        if self.end is not None:
            kwargs['end'] = self.end
        if self.every is not None:
            kwargs['every'] = self.every
        if self.partitions is not None:
            kwargs['partitions'] = self.partitions
        if self.start_inclusive is not True:
            kwargs['start_inclusive'] = self.start_inclusive
        if self.end_exclusive is not True:
            kwargs['end_exclusive'] = self.end_exclusive
        if self.default_partition is not None:
            kwargs['default_partition'] = self.default_partition
        return 'django_greenplum.partition.RangePartition', [], kwargs


class ListPartition(_PartitionBase):
    """
    Generates a Greenplum PARTITION BY LIST clause.

    Example::

        ListPartition(
            column='region',
            partitions=[
                ('north', ['north', 'northeast']),
                ('south', ['south', 'southeast']),
            ],
        )

    Parameters
    ----------
    column : str
        Model field name to partition by.
    partitions : list of (name, values)
        Each element is a tuple of the partition name and a list of values
        that belong to that partition.
    default_partition : str, optional
        Name of a fall-back (``DEFAULT``) partition that captures any values
        not listed in *partitions*.  Rendered as ``DEFAULT PARTITION <name>``.
    """

    def __init__(self, column, partitions, default_partition=None):
        if not partitions:
            raise ValueError("'partitions' must be a non-empty list.")
        self.column = column
        self.partitions = partitions
        self.default_partition = default_partition

    def as_sql(self, schema_editor, model):
        """Return the PARTITION BY … clause to append to CREATE TABLE."""
        col = schema_editor.quote_name(self.column)
        parts = []
        for name, values in self.partitions:
            quoted_values = ', '.join(
                schema_editor.quote_value(v) for v in values
            )
            parts.append(
                "PARTITION %(name)s VALUES (%(values)s)" % {
                    'name'  : schema_editor.quote_name(name),
                    'values': quoted_values,
                }
            )
        if self.default_partition is not None:
            parts.append(
                'DEFAULT PARTITION %s' % schema_editor.quote_name(
                    self.default_partition
                )
            )
        return "PARTITION BY LIST (%(col)s) (\n    %(parts)s\n)" % {
            'col'  : col,
            'parts': ',\n    '.join(parts),
        }

    # ------------------------------------------------------------------
    # Migration serialization
    # ------------------------------------------------------------------

    def deconstruct(self):
        """Return ``(path, args, kwargs)`` for migration serialization."""
        kwargs = {'column': self.column, 'partitions': self.partitions}
        if self.default_partition is not None:
            kwargs['default_partition'] = self.default_partition
        return 'django_greenplum.partition.ListPartition', [], kwargs


# ===========================================================================
# Migration integration helpers
# ===========================================================================

def get_partition(model):
    """
    Return the Greenplum partition descriptor associated with *model*, or
    ``None`` if the model isn't partitioned.

    Looks in every place a descriptor may live so it works for live models
    (class-level ``greenplum_partition`` attribute), models reconstructed from
    migration state (partition stored as a Meta option) and the temporary
    models built during lossless table rebuilds (falls back to the registered
    live model).
    """
    meta = getattr(model, '_meta', None)
    if meta is not None:
        partition = getattr(meta, PARTITION_OPTION, None)
        if isinstance(partition, _PartitionBase):
            return partition
        original = getattr(meta, 'original_attrs', None)
        if original:
            partition = original.get(PARTITION_OPTION)
            if isinstance(partition, _PartitionBase):
                return partition

    if isinstance(model, type):
        partition = model.__dict__.get(PARTITION_OPTION)
        if isinstance(partition, _PartitionBase):
            return partition

    partition = getattr(model, PARTITION_OPTION, None)
    if isinstance(partition, _PartitionBase):
        return partition

    # Historical / temporary models don't carry custom class-level attributes;
    # fall back to the live model registered in the app registry.
    if meta is not None:
        from django.apps import apps
        try:
            real_model = apps.get_model(meta.app_label, meta.model_name)
        except Exception:
            real_model = None
        if real_model is not None and real_model is not model:
            return get_partition(real_model)
    return None


def _lift_partition_option(sender, **kwargs):
    """
    Copy a class-level ``greenplum_partition`` attribute into the model's Meta
    options (``_meta.original_attrs``) so that ``ModelState.from_model`` — and
    therefore ``makemigrations`` — captures it and can detect changes.
    """
    model = sender
    meta = getattr(model, '_meta', None)
    if meta is None or getattr(meta, 'abstract', False):
        return
    original = getattr(meta, 'original_attrs', None)
    if original is None or PARTITION_OPTION in original:
        # Already captured (e.g. models rendered from migration state, which
        # receive the option through Meta) — nothing to lift.
        return
    partition = None
    if isinstance(model, type):
        partition = model.__dict__.get(PARTITION_OPTION)
    if not isinstance(partition, _PartitionBase):
        return
    setattr(meta, PARTITION_OPTION, partition)
    original[PARTITION_OPTION] = partition


def install_partition_migration_support():
    """
    Teach Django's migration framework about the ``greenplum_partition`` model
    option so ``makemigrations`` detects partition additions, changes and
    removals.  Safe to call more than once.

    Wired up from :class:`django_greenplum.apps.GreenplumConfig.ready`.
    """
    import django.db.models.options as options_module
    import django.db.migrations.state as state_module
    from django.db.migrations.operations.models import AlterModelOptions
    from django.db.models.signals import class_prepared
    from django.apps import apps

    # 1. Register the option name so Options.contribute_to_class accepts it and
    #    ModelState.from_model captures it.  ``DEFAULT_NAMES`` is an immutable
    #    tuple that ``state`` imported by value, so patch both bindings.
    if PARTITION_OPTION not in options_module.DEFAULT_NAMES:
        options_module.DEFAULT_NAMES = (
                options_module.DEFAULT_NAMES + (PARTITION_OPTION,)
        )
    if PARTITION_OPTION not in state_module.DEFAULT_NAMES:
        state_module.DEFAULT_NAMES = (
                state_module.DEFAULT_NAMES + (PARTITION_OPTION,)
        )

    # 2. Make the autodetector diff and preserve the option (it drives
    #    generate_altered_options / CreateModel option handling).
    if PARTITION_OPTION not in AlterModelOptions.ALTER_OPTION_KEYS:
        AlterModelOptions.ALTER_OPTION_KEYS.append(PARTITION_OPTION)

    # 3. Lift the class-level attribute into Meta options for models defined
    #    from now on, and for those already loaded when ready() runs.
    class_prepared.connect(_lift_partition_option, dispatch_uid='gp_partition_lift')
    for model in apps.get_models():
        _lift_partition_option(sender=model)




