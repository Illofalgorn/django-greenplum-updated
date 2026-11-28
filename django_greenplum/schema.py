import copy

from django.apps.registry import Apps
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.backends.ddl_references import IndexColumns, Statement, Table, IndexName
from django.db.backends.utils import strip_quotes
from django.db.utils import NotSupportedError

from .partition import get_partition
from .psycopg_any import sql


class DatabaseSchemaEditor(BaseDatabaseSchemaEditor):
    sql_create_table = "CREATE TABLE %(table)s (%(definition)s) DISTRIBUTED BY (%(key)s)"
    # Greenplum warehouses are frequently rebuilt out-of-band (dropping data
    # tables directly) while Django's ``django_migrations`` bookkeeping lives
    # on in the same database.  This leaves the migration state and the actual
    # tables out of sync: unapplying a migration (``migrate <app> zero``) then
    # emits a plain ``DROP TABLE`` for a table that no longer exists and aborts,
    # which in turn blocks re-running the migration to recreate the tables.
    # Make table drops idempotent so migrations can always be rolled back and
    # re-applied cleanly.
    sql_delete_table = "DROP TABLE IF EXISTS %(table)s CASCADE"
    sql_create_sequence = "CREATE SEQUENCE %(sequence)s"
    sql_delete_sequence = "DROP SEQUENCE IF EXISTS %(sequence)s CASCADE"
    sql_set_sequence_max = "SELECT setval('%(sequence)s', MAX(%(column)s)) FROM %(table)s"
    sql_set_sequence_owner = 'ALTER SEQUENCE %(sequence)s OWNED BY %(table)s.%(column)s'

    sql_create_index = (
        'CREATE INDEX %(name)s ON %(table)s%(using)s '
        '(%(columns)s)%(include)s%(extra)s%(condition)s'
    )
    sql_create_unique_index = "CREATE UNIQUE INDEX %(name)s ON %(table)s (%(key)s,%(columns)s)%(include)s%(condition)s"
    sql_create_index_concurrently = (
        'CREATE INDEX CONCURRENTLY %(name)s ON %(table)s%(using)s '
        '(%(columns)s)%(include)s%(extra)s%(condition)s'
    )
    sql_delete_index = "DROP INDEX IF EXISTS %(name)s"
    sql_create_unique = "ALTER TABLE %(table)s ADD CONSTRAINT %(name)s UNIQUE (%(key)s,%(columns)s)%(deferrable)s"
    sql_delete_index_concurrently = "DROP INDEX CONCURRENTLY IF EXISTS %(name)s"

    # Setting the constraint to IMMEDIATE to allow changing data in the same
    # transaction.
    sql_create_column_inline_fk = (
        'CONSTRAINT %(name)s REFERENCES %(to_table)s(%(to_column)s)%(deferrable)s'
        '; SET CONSTRAINTS %(namespace)s%(name)s IMMEDIATE'
    )
    # Setting the constraint to IMMEDIATE runs any deferred checks to allow
    # dropping it in the same transaction.
    sql_delete_fk = "SET CONSTRAINTS %(name)s IMMEDIATE; ALTER TABLE %(table)s DROP CONSTRAINT %(name)s"

    sql_delete_procedure = 'DROP FUNCTION %(procedure)s(%(param_types)s)'

    def execute(self, sql_statement, params=()):
        # Merge the query client-side, as PostgreSQL won't do it server-side.
        if params is None:
            return super().execute(sql_statement, params)
        sql_merged = self.connection.ops.compose_sql(str(sql_statement), params)
        # Don't let the superclass touch anything.
        return super().execute(sql_merged, None)

    def quote_value(self, value):
        return sql.quote(value, self.connection.connection)

    def _field_indexes_sql(self, model, field):
        output = super()._field_indexes_sql(model, field)
        like_index_statement = self._create_like_index_sql(model, field)
        if like_index_statement is not None:
            output.append(like_index_statement)
        return output

    def _field_data_type(self, field):
        if field.is_relation:
            return field.rel_db_type(self.connection)
        return self.connection.data_types.get(
            field.get_internal_type(),
            field.db_type(self.connection),
        )

    def _field_base_data_types(self, field):
        # Yield base data types for array fields.
        if field.base_field.get_internal_type() == 'ArrayField':
            yield from self._field_base_data_types(field.base_field)
        else:
            yield self._field_data_type(field.base_field)

    def _create_like_index_sql(self, model, field):
        """
		Return the statement to create an index with varchar operator pattern
		when the column type is 'varchar' or 'text', otherwise return None.
		"""
        db_type = field.db_type(connection=self.connection)
        if db_type is not None and (field.db_index or field.unique):
            # Fields with database column types of `varchar` and `text` need
            # a second index that specifies their operator class, which is
            # needed when performing correct LIKE queries outside the
            # C locale. See #12234.
            #
            # The same doesn't apply to array fields such as varchar[size]
            # and text[size], so skip them.
            if '[' in db_type:
                return None
            if db_type.startswith('varchar'):
                return self._create_index_sql(
                    model,
                    fields=[field],
                    suffix='_like',
                    opclasses=['varchar_pattern_ops'],
                )
            elif db_type.startswith('text'):
                return self._create_index_sql(
                    model,
                    fields=[field],
                    suffix='_like',
                    opclasses=['text_pattern_ops'],
                )
        return None

    def _alter_column_type_sql(self, model, old_field, new_field, new_type, old_collation=None, new_collation=None):
        self.sql_alter_column_type = 'ALTER COLUMN %(column)s TYPE %(type)s'
        # Cast when data type changed.
        using_sql = ' USING %(column)s::%(type)s'
        new_internal_type = new_field.get_internal_type()
        old_internal_type = old_field.get_internal_type()
        if new_internal_type == 'ArrayField' and new_internal_type == old_internal_type:
            # Compare base data types for array fields.
            if list(self._field_base_data_types(old_field)) != list(self._field_base_data_types(new_field)):
                self.sql_alter_column_type += using_sql
        elif self._field_data_type(old_field) != self._field_data_type(new_field):
            self.sql_alter_column_type += using_sql
        # Make ALTER TYPE with SERIAL make sense.
        table = strip_quotes(model._meta.db_table)
        serial_fields_map = {'bigserial': 'bigint', 'serial': 'integer', 'smallserial': 'smallint'}
        if new_type.lower() in serial_fields_map:
            column = strip_quotes(new_field.column)
            sequence_name = "%s_%s_seq" % (table, column)
            return (
                (
                    self.sql_alter_column_type % {
                        "column": self.quote_name(column),
                        "type"  : serial_fields_map[new_type.lower()],
                    },
                    [],
                ),
                [
                    (
                        self.sql_delete_sequence % {
                            "sequence": self.quote_name(sequence_name),
                        },
                        [],
                    ),
                    (
                        self.sql_create_sequence % {
                            "sequence": self.quote_name(sequence_name),
                        },
                        [],
                    ),
                    (
                        self.sql_alter_column % {
                            "table"  : self.quote_name(table),
                            "changes": self.sql_alter_column_default % {
                                "column" : self.quote_name(column),
                                "default": "nextval('%s')" % self.quote_name(sequence_name),
                            }
                        },
                        [],
                    ),
                    (
                        self.sql_set_sequence_max % {
                            "table"   : self.quote_name(table),
                            "column"  : self.quote_name(column),
                            "sequence": self.quote_name(sequence_name),
                        },
                        [],
                    ),
                    (
                        self.sql_set_sequence_owner % {
                            'table'   : self.quote_name(table),
                            'column'  : self.quote_name(column),
                            'sequence': self.quote_name(sequence_name),
                        },
                        [],
                    ),
                ],
            )
        elif old_field.db_parameters(connection=self.connection)['type'] in serial_fields_map:
            # Drop the sequence if migrating away from AutoField.
            column = strip_quotes(new_field.column)
            sequence_name = '%s_%s_seq' % (table, column)
            fragment, _ = super()._alter_column_type_sql(model, old_field, new_field, new_type, old_collation, new_collation)
            return fragment, [
                (
                    self.sql_delete_sequence % {
                        'sequence': self.quote_name(sequence_name),
                    },
                    [],
                ),
            ]
        else:
            return super()._alter_column_type_sql(model, old_field, new_field, new_type, old_collation, new_collation)

    def _alter_field(self, model, old_field, new_field, old_type, new_type,
                     old_db_params, new_db_params, strict=False):
        # Greenplum rejects a number of in-place ALTERs that PostgreSQL
        # accepts (e.g. changing the type of a column that participates in a
        # PRIMARY KEY / UNIQUE constraint or in the distribution key).  When
        # the type actually changes, attempt the regular path inside a
        # savepoint and, if Greenplum refuses, transparently fall back to a
        # lossless table rebuild that preserves every row.
        if old_type != new_type and self.connection.in_atomic_block:
            sid = self.connection.savepoint()
            try:
                self._alter_field_impl(
                    model, old_field, new_field, old_type, new_type,
                    old_db_params, new_db_params, strict,
                )
            except NotSupportedError:
                self.connection.savepoint_rollback(sid)
                self._gp_remake_table(
                    model, alter_fields=[(old_field, new_field)],
                )
            else:
                self.connection.savepoint_commit(sid)
        else:
            self._alter_field_impl(
                model, old_field, new_field, old_type, new_type,
                old_db_params, new_db_params, strict,
            )

    def _gp_remake_table(self, model, *, alter_fields=None,
                         create_field=None, delete_field=None):
        """
        Lossless fallback for schema changes Greenplum refuses to perform in
        place (for instance ``ALTER COLUMN ... TYPE`` on a column that takes
        part in a PRIMARY KEY / UNIQUE constraint or in the distribution key).

        The table is rebuilt rather than mutated: a ``new__<table>`` table is
        created with the target schema, every row is copied across (casting
        altered columns), the original table is dropped and the new one is
        renamed into its place.  Sequences backing AutoField columns are
        renamed to their canonical names and re-synced so identity values
        continue where they left off.
        """
        alter_fields = alter_fields or []
        orig_table = strip_quotes(model._meta.db_table)

        # Work out the new set of fields and how to populate each column of the
        # rebuilt table from the original one.  ``mapping`` maps *new* column
        # names to the (already quoted) SQL expression selecting their value.
        body = {f.name: f for f in model._meta.local_concrete_fields}
        mapping = {
            f.column: self.quote_name(f.column)
            for f in model._meta.local_concrete_fields
        }
        rename_mapping = {}

        for old_field, new_field in alter_fields:
            body.pop(old_field.name, None)
            mapping.pop(old_field.column, None)
            body[new_field.name] = new_field
            rename_mapping[old_field.name] = new_field.name
            old_col = self.quote_name(old_field.column)
            new_db_type = new_field.db_type(self.connection)
            if old_field.null and not new_field.null:
                default = self.quote_value(self.effective_default(new_field))
                value = 'coalesce(%s, %s)' % (old_col, default)
            else:
                value = old_col
            if new_db_type is not None:
                mapping[new_field.column] = '%s::%s' % (value, new_db_type)
            else:
                mapping[new_field.column] = value

        if create_field is not None:
            body[create_field.name] = create_field
            # A brand-new column has no source data; rely on its default/NULL,
            # so it is deliberately absent from the copy mapping.
        if delete_field is not None:
            body.pop(delete_field.name, None)
            mapping.pop(delete_field.column, None)

        apps = Apps()
        unique_together = [
            [rename_mapping.get(n, n) for n in unique]
            for unique in model._meta.unique_together
        ]
        indexes = model._meta.indexes
        constraints = list(model._meta.constraints)

        # A model reusing the original table name so self-referential foreign
        # keys resolve. It is never materialised as a table.
        body_copy = copy.deepcopy(body)
        body_copy['Meta'] = type('Meta', (), {
            'app_label': model._meta.app_label,
            'db_table': model._meta.db_table,
            'unique_together': unique_together,
            'indexes': indexes,
            'constraints': constraints,
            'apps': apps,
        })
        body_copy['__module__'] = model.__module__
        type(model._meta.object_name, model.__bases__, body_copy)

        # The temporary model backing the rebuilt table.
        new_table = 'new__%s' % orig_table
        body_copy = copy.deepcopy(body)
        body_copy['Meta'] = type('Meta', (), {
            'app_label': model._meta.app_label,
            'db_table': new_table,
            'unique_together': unique_together,
            'indexes': indexes,
            'constraints': constraints,
            'apps': apps,
        })
        body_copy['__module__'] = model.__module__
        new_model = type(
            'New%s' % model._meta.object_name, model.__bases__, body_copy,
        )

        # Preserve the Greenplum partition descriptor so the rebuilt table
        # keeps its partitioning scheme.
        partition = get_partition(model)
        if partition is not None:
            new_model.greenplum_partition = partition

        # Isolate the deferred SQL produced while (re)creating the table so
        # that unrelated pending statements are not flushed prematurely.
        saved_deferred = self.deferred_sql
        self.deferred_sql = []
        try:
            self.create_model(new_model)
            # Copy data across, casting altered columns.
            self.execute(
                'INSERT INTO %s (%s) SELECT %s FROM %s' % (
                    self.quote_name(new_table),
                    ', '.join(self.quote_name(c) for c in mapping),
                    ', '.join(mapping.values()),
                    self.quote_name(orig_table),
                )
            )
            # Drop the original table (its owned sequences go with it).
            self.execute(
                self.sql_delete_table % {'table': self.quote_name(orig_table)}
            )
            for sql in list(self.deferred_sql):
                if isinstance(sql, Statement) and sql.references_table(orig_table):
                    self.deferred_sql.remove(sql)
            # Rename new__<table> -> <table>; also rewrites deferred refs.
            self.alter_db_table(new_model, new_table, orig_table)
            # Re-sync sequences backing AutoField columns.
            for field in new_model._meta.local_fields:
                if field.get_internal_type() in (
                    'AutoField', 'BigAutoField', 'SmallAutoField',
                ):
                    column = strip_quotes(field.column)
                    tmp_seq = '%s_%s_seq' % (new_table, column)
                    final_seq = '%s_%s_seq' % (orig_table, column)
                    self.execute('ALTER SEQUENCE %s RENAME TO %s' % (
                        self.quote_name(tmp_seq), self.quote_name(final_seq),
                    ))
                    self.execute(self.sql_set_sequence_owner % {
                        'sequence': self.quote_name(final_seq),
                        'table': self.quote_name(orig_table),
                        'column': self.quote_name(column),
                    })
                    self.execute(
                        "SELECT setval('%(seq)s', "
                        "COALESCE((SELECT MAX(%(col)s) FROM %(table)s), 1), "
                        "(SELECT MAX(%(col)s) FROM %(table)s) IS NOT NULL)" % {
                            'seq': self.quote_name(final_seq),
                            'col': self.quote_name(column),
                            'table': self.quote_name(orig_table),
                        }
                    )
            for sql in self.deferred_sql:
                self.execute(sql)
        finally:
            self.deferred_sql = saved_deferred

    def _alter_field_impl(self, model, old_field, new_field, old_type, new_type,
                          old_db_params, new_db_params, strict=False):
        #   Drop indexes on varchar/text/citext columns that are changing to a
        # different type.
        if (old_field.db_index or old_field.unique) and (
                (old_type.startswith('varchar') and not new_type.startswith('varchar')) or
                (old_type.startswith('text') and not new_type.startswith('text')) or
                (old_type.startswith('citext') and not new_type.startswith('citext'))
        ):
            index_name = self._create_index_name(model._meta.db_table, [old_field.column], suffix='_like')
            self.execute(self._delete_index_sql(model, index_name))

        # Greenplum forbids ALTER COLUMN TYPE when a PK or UNIQUE constraint
        # exists on that column. Drop them before the type change and recreate
        # afterward (only when the type actually changes and the constraint
        # stays — Django's base _alter_field handles the case where unique is
        # being removed or added, but not when it stays unchanged).
        gp_dropped_pk = False
        gp_dropped_unique_names = []
        if old_type != new_type:
            if old_field.primary_key and new_field.primary_key:
                pk_names = self._constraint_names(
                    model, [old_field.column], primary_key=True
                )
                for name in pk_names:
                    self.execute(self._delete_primary_key_sql(model, name))
                gp_dropped_pk = bool(pk_names)
            elif old_field.unique and new_field.unique and not old_field.primary_key:
                unique_names = self._constraint_names(
                    model, [old_field.column], unique=True, primary_key=False
                )
                for name in unique_names:
                    self.execute(self._delete_unique_sql(model, name))
                gp_dropped_unique_names = unique_names

        super()._alter_field(
            model, old_field, new_field, old_type, new_type, old_db_params,
            new_db_params, strict,
        )

        # Recreate Greenplum-dropped constraints (super() won't, because
        # from its perspective the constraint didn't change).
        if gp_dropped_pk:
            self.execute(self._create_primary_key_sql(model, new_field))
        if gp_dropped_unique_names:
            self.execute(self._create_unique_sql(model, [new_field]))

        # Added an index? Create any PostgreSQL-specific indexes.
        if ((not (old_field.db_index or old_field.unique) and new_field.db_index) or
                (not old_field.unique and new_field.unique)):
            like_index_statement = self._create_like_index_sql(model, new_field)
            if like_index_statement is not None:
                self.execute(like_index_statement)

        # Removed an index? Drop any PostgreSQL-specific indexes.
        if old_field.unique and not (new_field.db_index or new_field.unique):
            index_to_remove = self._create_index_name(model._meta.db_table, [old_field.column], suffix='_like')
            self.execute(self._delete_index_sql(model, index_to_remove))

    def _index_columns(self, table, columns, col_suffixes, opclasses):
        if opclasses:
            return IndexColumns(table, columns, self.quote_name, col_suffixes=col_suffixes, opclasses=opclasses)
        return super()._index_columns(table, columns, col_suffixes, opclasses)

    def _create_unique_sql(
            self, model, columns, name=None, condition=None, deferrable=None,
            include=None, opclasses=None,
    ):
        # Django 4+ may pass field objects instead of column name strings.
        columns = [col.column if hasattr(col, 'column') else col for col in columns]
        if (
                (
                        deferrable and
                        not self.connection.features.supports_deferrable_unique_constraints
                ) or
                (condition and not self.connection.features.supports_partial_indexes) or
                (include and not self.connection.features.supports_covering_indexes)
        ):
            return None

        def create_unique_name(*args, **kwargs):
            return self.quote_name(self._create_index_name(*args, **kwargs))

        table = Table(model._meta.db_table, self.quote_name)
        if name is None:
            name = IndexName(model._meta.db_table, columns, '_uniq', create_unique_name)
        else:
            name = self.quote_name(name)
        columns = self._index_columns(table, columns, col_suffixes=(), opclasses=opclasses)
        if condition or include or opclasses:
            sql = self.sql_create_unique_index
        else:
            sql = self.sql_create_unique
        return Statement(
            sql,
            table=table,
            name=name,
            columns=columns,
            key=self.quote_name(model._meta.pk.column),
            condition=self._index_condition_sql(condition),
            deferrable=self._deferrable_constraint_sql(deferrable),
            include=self._index_include_sql(model, include),
        )

    def add_index(self, model, index, concurrently=False):
        self.execute(index.create_sql(model, self, concurrently=concurrently), params=None)

    def remove_index(self, model, index, concurrently=False):
        self.execute(index.remove_sql(model, self, concurrently=concurrently))

    def _delete_index_sql(self, model, name, sql=None, concurrently=False):
        sql = self.sql_delete_index_concurrently if concurrently else self.sql_delete_index
        return super()._delete_index_sql(model, name, sql)

    def table_sql(self, model):
        """Take a model and return its table definition."""
        # Resolve the Greenplum partition descriptor early so we can adjust
        # column definitions (e.g. strip inline PRIMARY KEY) before building
        # the SQL.  Historical (reconstructed) models used during migrations
        # don't carry custom class-level attributes, so fall back to the live
        # model registered in the app registry.
        partition = get_partition(model)

        # Add any unique_togethers (always deferred, as some fields might be
        # created afterwards, like geometry fields with some backends).
        for fields in model._meta.unique_together:
            columns = [model._meta.get_field(field).column for field in fields]
            self.deferred_sql.append(self._create_unique_sql(model, columns))
        # Create column SQL, add FK deferreds if needed.
        column_sqls = []
        params = []
        for field in model._meta.local_fields:
            # SQL.
            definition, extra_params = self.column_sql(model, field)
            if definition is None:
                continue
            # Greenplum: inline UNIQUE on a single column violates the rule
            # "DISTRIBUTED BY key must be a subset of every UNIQUE constraint".
            # Strip the inline UNIQUE keyword and defer it as an ALTER TABLE
            # that will include the distribution key (handled by _create_unique_sql).
            if field.unique and not field.primary_key:
                # The inline UNIQUE keyword is emitted by column_sql() as the
                # trailing token of the definition, so strip it from the end
                # only.  A blind str.replace(' UNIQUE', ...) could corrupt an
                # earlier occurrence (e.g. inside a DEFAULT string literal).
                if definition.endswith(' UNIQUE'):
                    definition = definition[:-len(' UNIQUE')]
                self.deferred_sql.append(self._create_unique_sql(model, [field]))
            # Greenplum: PRIMARY KEY constraints on partitioned tables are not
            # supported.  Strip the inline PRIMARY KEY keyword so that the
            # CREATE TABLE … PARTITION BY … statement is accepted.  The NOT
            # NULL constraint (added by column_sql before PRIMARY KEY) is
            # preserved, and DISTRIBUTED BY already encodes the locality
            # requirement without needing an enforced PK constraint.
            if field.primary_key and partition is not None:
                # Same reasoning as for UNIQUE above: the PRIMARY KEY keyword is
                # the trailing token, so remove it from the end only to avoid
                # corrupting any earlier ' PRIMARY KEY' substring.
                if definition.endswith(' PRIMARY KEY'):
                    definition = definition[:-len(' PRIMARY KEY')]
            # Check constraints can go on the column SQL here.
            db_params = field.db_parameters(connection=self.connection)
            if db_params['check']:
                definition += ' ' + self.sql_check_constraint % db_params
            # Autoincrement SQL (for backends with inline variant).
            col_type_suffix = field.db_type_suffix(connection=self.connection)
            if col_type_suffix:
                definition += ' %s' % col_type_suffix
            params.extend(extra_params)
            # FK.
            if field.remote_field and field.db_constraint:
                to_table = field.remote_field.model._meta.db_table
                to_column = field.remote_field.model._meta.get_field(field.remote_field.field_name).column
                if self.sql_create_inline_fk:
                    definition += ' ' + self.sql_create_inline_fk % {
                        'to_table' : self.quote_name(to_table),
                        'to_column': self.quote_name(to_column),
                    }
                elif self.connection.features.supports_foreign_keys:
                    self.deferred_sql.append(self._create_fk_sql(model, field, '_fk_%(to_table)s_%(to_column)s'))
            # Add the SQL to our big list.
            column_sqls.append('%s %s' % (
                self.quote_name(field.column),
                definition,
            ))
            # Autoincrement SQL (for backends with post table definition
            # variant).
            if field.get_internal_type() in ('AutoField', 'BigAutoField', 'SmallAutoField'):
                autoinc_sql = self.connection.ops.autoinc_sql(model._meta.db_table, field.column)
                if autoinc_sql:
                    self.deferred_sql.extend(autoinc_sql)
        constraints = [constraint.constraint_sql(model, self) for constraint in model._meta.constraints]
        sql = self.sql_create_table % {
            'table'     : self.quote_name(model._meta.db_table),
            'definition': ', '.join(constraint for constraint in (*column_sqls, *constraints) if constraint),
            'key'       : self.quote_name(model._meta.pk.column),
        }
        if model._meta.db_tablespace:
            tablespace_sql = self.connection.ops.tablespace_sql(model._meta.db_tablespace)
            if tablespace_sql:
                sql += ' ' + tablespace_sql
        if partition is not None:
            sql += ' ' + partition.as_sql(self, model)
        return sql, params

    def _create_index_sql(
            self, model, *, fields=None, name=None, suffix='', using='',
            db_tablespace=None, col_suffixes=(), sql=None, opclasses=(),
            condition=None, concurrently=False, include=None, expressions=None,
    ):
        sql = self.sql_create_index if not concurrently else self.sql_create_index_concurrently
        return super()._create_index_sql(
            model, fields=fields, name=name, suffix=suffix, using=using,
            db_tablespace=db_tablespace, col_suffixes=col_suffixes, sql=sql,
            opclasses=opclasses, condition=condition, include=include,
            expressions=expressions,
        )
