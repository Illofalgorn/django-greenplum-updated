from collections import namedtuple
from datetime import date, datetime
import re

from django.db.backends.base.introspection import (
    BaseDatabaseIntrospection,
    FieldInfo as BaseFieldInfo,
    TableInfo as BaseTableInfo,
)
from django.db.models import Index
from django_greenplum.partition import RangePartition, ListPartition

try:
    from django.db.models import DB_CASCADE, DB_SET_DEFAULT, DB_SET_NULL, DO_NOTHING

    _HAS_DB_ON_DELETE = True
except ImportError:
    _HAS_DB_ON_DELETE = False

FieldInfo = namedtuple('FieldInfo', [*BaseFieldInfo._fields, 'is_autofield', 'comment'])
TableInfo = namedtuple('TableInfo', [*BaseTableInfo._fields, 'comment'])
PARTITION_CLASSES = {
    'range': RangePartition,
    'list' : ListPartition,
}

class DatabaseIntrospection(BaseDatabaseIntrospection):
    # Maps type codes to Django Field types.
    data_types_reverse = {
        16  : 'BooleanField',
        17  : 'BinaryField',
        20  : 'BigIntegerField',
        21  : 'SmallIntegerField',
        23  : 'IntegerField',
        25  : 'TextField',
        700 : 'FloatField',
        701 : 'FloatField',
        869 : 'GenericIPAddressField',
        1042: 'CharField',  # blank-padded
        1043: 'CharField',
        1082: 'DateField',
        1083: 'TimeField',
        1114: 'DateTimeField',
        1184: 'DateTimeField',
        1186: 'DurationField',
        1266: 'TimeField',
        1700: 'DecimalField',
        2950: 'UUIDField',
        3802: 'JSONField',
    }
    # A hook for subclasses.
    index_default_access_method = 'btree'

    ignored_tables = []

    if _HAS_DB_ON_DELETE:
        on_delete_types = {
            'a': DO_NOTHING,
            'c': DB_CASCADE,
            'd': DB_SET_DEFAULT,
            'n': DB_SET_NULL,
        }

    def get_field_type(self, data_type, description):
        field_type = super().get_field_type(data_type, description)
        if getattr(description, 'is_autofield', False) or (
            description.default and 'nextval' in description.default
        ):
            if field_type == 'IntegerField':
                return 'AutoField'
            elif field_type == 'BigIntegerField':
                return 'BigAutoField'
            elif field_type == 'SmallIntegerField':
                return 'SmallAutoField'
        return field_type

    def get_table_list(self, cursor):
        """Return a list of table and view names in the current database."""
        # ``pg_class.relispartition`` only exists on PostgreSQL 10+ (Greenplum 7+).
        # Greenplum 6 is based on PostgreSQL 9.4 and tracks child partition leaf
        # tables in ``pg_catalog.pg_partition_rule``.  Mark child partitions as
        # ``'p'`` on both versions so ``table_names()`` and ``inspectdb`` exclude
        # them by default while ``inspectdb --include-partitions`` still works.
        partition_predicate = (
            'c.relispartition'
            if self.connection.features.supports_table_partitions
            else (
                'EXISTS ('
                'SELECT 1 FROM pg_catalog.pg_partition_rule r '
                'WHERE r.parchildrelid = c.oid'
                ')'
            )
        )
        cursor.execute("""
            SELECT
                c.relname,
                CASE
                    WHEN {pred} THEN 'p'
                    WHEN c.relkind IN ('m', 'v') THEN 'v'
                    ELSE 't'
                END,
                obj_description(c.oid, 'pg_class')
            FROM pg_catalog.pg_class c
            LEFT JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('f', 'm', 'p', 'r', 'v', 'x')
                AND n.nspname NOT IN ('pg_catalog', 'pg_toast')
                AND pg_catalog.pg_table_is_visible(c.oid)
        """.format(pred=partition_predicate))
        return [
            TableInfo(*row)
            for row in cursor.fetchall()
            if row[0] not in self.ignored_tables
        ]

    def get_table_description(self, cursor, table_name):
        """
        Return a description of the table with the DB-API cursor.description
        interface.
        """
        # Query the pg_catalog tables as cursor.description does not reliably
        # return the nullable property and information_schema.columns does not
        # contain details of materialized views.
        # ``pg_attribute.attidentity`` only exists on PostgreSQL 10+ (GP7+).
        autofield_expr = (
            "a.attidentity != ''"
            if self.connection.features.supports_table_partitions
            else 'FALSE'
        )
        schema, relname = self._parse_table_identifier(table_name)
        lookup_name = relname or table_name
        schema_clause, params = self._schema_filter_sql(schema, lookup_name)
        cursor.execute(
            """
            SELECT
                c.oid,
                n.nspname,
                a.attname AS column_name,
                NOT (a.attnotnull OR (t.typtype = 'd' AND t.typnotnull)) AS is_nullable,
                pg_get_expr(ad.adbin, ad.adrelid) AS column_default,
                CASE WHEN collname = 'default' THEN NULL ELSE collname END AS collation,
                {autofield} AS is_autofield,
                col_description(a.attrelid, a.attnum) AS column_comment
            FROM pg_attribute a
            LEFT JOIN pg_attrdef ad ON a.attrelid = ad.adrelid AND a.attnum = ad.adnum
            LEFT JOIN pg_collation co ON a.attcollation = co.oid
            JOIN pg_type t ON a.atttypid = t.oid
            JOIN pg_class c ON a.attrelid = c.oid
            JOIN pg_namespace n ON c.relnamespace = n.oid
            WHERE c.relkind IN ('f', 'm', 'p', 'r', 'v', 'x')
              AND c.relname = %s
              {schema_clause}
              AND a.attnum > 0
              AND NOT a.attisdropped
            ORDER BY
              pg_catalog.pg_table_is_visible(c.oid) DESC,
              n.nspname ASC,
              a.attnum ASC
            """.format(autofield=autofield_expr, schema_clause=schema_clause),
            params,
        )
        rows = cursor.fetchall()
        quote_name = self.connection.ops.quote_name
        if rows:
            target_oid, resolved_schema = rows[0][0], rows[0][1]
            field_map = {row[2]: row[3:] for row in rows if row[0] == target_oid}
            target_sql = '%s.%s' % (quote_name(resolved_schema), quote_name(lookup_name))
        else:
            field_map = {}
            target_sql = (
                '%s.%s' % (quote_name(schema), quote_name(lookup_name))
                if schema
                else quote_name(lookup_name)
            )
        cursor.execute("SELECT * FROM %s LIMIT 1" % target_sql)
        return [
            FieldInfo(
                line.name,
                line.type_code,
                # display_size is always None on psycopg2.
                line.internal_size if line.display_size is None else line.display_size,
                line.internal_size,
                # precision and scale are always 2^16 - 1 on psycopg2 for
                # DecimalFields with no precision.
                None if line.precision == 2**16 - 1 else line.precision,
                None if line.scale == 2**16 - 1 else line.scale,
                *field_map[line.name],
            )
            for line in cursor.description
        ]

    def get_sequences(self, cursor, table_name, table_fields=()):
        schema, relname = self._parse_table_identifier(table_name)
        if not relname:
            return []
        schema_clause, params = self._schema_filter_sql(schema, relname)
        cursor.execute(
            """
            SELECT
                tbl.oid,
                s.relname AS sequence_name,
                a.attname AS colname
            FROM pg_class s
            JOIN pg_depend d ON d.objid = s.oid
                AND d.classid = 'pg_class'::regclass
                AND d.refclassid = 'pg_class'::regclass
            JOIN pg_attribute a ON d.refobjid = a.attrelid
                AND d.refobjsubid = a.attnum
            JOIN pg_class tbl ON tbl.oid = d.refobjid
            JOIN pg_namespace n ON n.oid = tbl.relnamespace
            WHERE s.relkind = 'S'
              AND tbl.relname = %%s
              %s
            ORDER BY
                pg_catalog.pg_table_is_visible(tbl.oid) DESC,
                n.nspname ASC
            """ % schema_clause,
            params,
        )
        rows = cursor.fetchall()
        if not rows:
            return []
        target_oid = rows[0][0]
        return [
            {'name': row[1], 'table': table_name, 'column': row[2]}
            for row in rows
            if row[0] == target_oid
        ]

    def _get_foreign_key_rows(self, cursor, table_name):
        schema, relname = self._parse_table_identifier(table_name)
        if not relname:
            return []
        schema_clause, params = self._schema_filter_sql(schema, relname)
        cursor.execute(
            """
            SELECT
                c1.oid,
                a1.attname,
                c2.relname,
                a2.attname,
                con.confdeltype::text
            FROM pg_constraint con
            LEFT JOIN pg_class c1 ON con.conrelid = c1.oid
            LEFT JOIN pg_namespace n ON n.oid = c1.relnamespace
            LEFT JOIN pg_class c2 ON con.confrelid = c2.oid
            LEFT JOIN pg_attribute a1 ON c1.oid = a1.attrelid AND a1.attnum = con.conkey[1]
            LEFT JOIN pg_attribute a2 ON c2.oid = a2.attrelid AND a2.attnum = con.confkey[1]
            WHERE c1.relname = %%s
              %s
              AND con.contype = 'f'
              AND c1.relnamespace = c2.relnamespace
            ORDER BY
                pg_catalog.pg_table_is_visible(c1.oid) DESC,
                n.nspname ASC
            """ % schema_clause,
            params,
        )
        rows = cursor.fetchall()
        if not rows:
            return []
        target_oid = rows[0][0]
        return [row[1:] for row in rows if row[0] == target_oid]

    def get_relations(self, cursor, table_name):
        """
        Return a dictionary representing all foreign key relationships on the
        given table.
        """
        fk_rows = self._get_foreign_key_rows(cursor, table_name)
        if _HAS_DB_ON_DELETE:
            return {
                row[0]: (row[2], row[1], self.on_delete_types.get(row[3]))
                for row in fk_rows
            }
        return {row[0]: (row[2], row[1]) for row in fk_rows}

    def get_key_columns(self, cursor, table_name):
        return [row[:3] for row in self._get_foreign_key_rows(cursor, table_name)]

    def get_constraints(self, cursor, table_name):
        """
        Retrieve any constraints or keys (unique, pk, fk, check, index) across
        one or more columns. Also retrieve the definition of expression-based
        indexes.
        """
        schema, relname = self._parse_table_identifier(table_name)
        if not relname:
            return {}
        schema_clause, params = self._schema_filter_sql(schema, relname)
        target_oid_sql = (
            """
            (
                SELECT c0.oid
                FROM pg_catalog.pg_class c0
                JOIN pg_catalog.pg_namespace n ON n.oid = c0.relnamespace
                WHERE c0.relname = %%s
                  AND c0.relkind IN ('f', 'm', 'p', 'r', 'v', 'x')
                  %s
                ORDER BY
                    pg_catalog.pg_table_is_visible(c0.oid) DESC,
                    n.nspname ASC
                LIMIT 1
            )
            """ % schema_clause
        )

        constraints = {}
        # Loop over the key table, collecting things as constraints. The column
        # array must return column names in the same order in which they were
        # created.
        cursor.execute(
            """
            SELECT c.conname,
                   array(
                       SELECT attname
                       FROM unnest(c.conkey) WITH ORDINALITY cols(colid, arridx)
                       JOIN pg_attribute AS ca ON cols.colid = ca.attnum
                       WHERE ca.attrelid = c.conrelid
                       ORDER BY cols.arridx
                   ),
                   c.contype::text,
                   (SELECT fkc.relname || '.' || fka.attname
                    FROM pg_attribute AS fka
                    JOIN pg_class AS fkc ON fka.attrelid = fkc.oid
                    WHERE fka.attrelid = c.confrelid
                      AND fka.attnum = c.confkey[1]),
                   cl.reloptions
            FROM pg_constraint AS c
            JOIN pg_class AS cl ON c.conrelid = cl.oid
            WHERE cl.oid = %s
              AND c.contype != 'n'
            """ % target_oid_sql,
            params,
        )
        for constraint, columns, kind, used_cols, options in cursor.fetchall():
            constraints[constraint] = {
                "columns"    : columns,
                "primary_key": kind == "p",
                "unique"     : kind in ["p", "u"],
                "foreign_key": tuple(used_cols.split(".", 1)) if kind == "f" else None,
                "check"      : kind == "c",
                "index"      : False,
                "definition" : None,
                "options"    : options,
            }
        # Now get indexes
        cursor.execute(
            """
            SELECT indexname,
                   array_agg(attname ORDER BY arridx),
                   indisunique,
                   indisprimary,
                   array_agg(ordering ORDER BY arridx),
                   amname,
                   exprdef,
                   s2.attoptions
            FROM (
                SELECT c2.relname AS indexname,
                       idx.*,
                       attr.attname,
                       am.amname,
                       CASE
                           WHEN idx.indexprs IS NOT NULL THEN
                               pg_get_indexdef(idx.indexrelid)
                       END AS exprdef,
                       CASE am.amname
                           WHEN %%s THEN
                               CASE (option & 1)
                                   WHEN 1 THEN 'DESC'
                                   ELSE 'ASC'
                               END
                       END AS ordering,
                       c2.reloptions AS attoptions
                FROM (
                    SELECT *
                    FROM pg_index i,
                         unnest(i.indkey, i.indoption) WITH ORDINALITY koi(key, option, arridx)
                ) idx
                LEFT JOIN pg_class c ON idx.indrelid = c.oid
                LEFT JOIN pg_class c2 ON idx.indexrelid = c2.oid
                LEFT JOIN pg_am am ON c2.relam = am.oid
                LEFT JOIN pg_attribute attr ON attr.attrelid = c.oid AND attr.attnum = idx.key
                WHERE c.oid = %s
            ) s2
            GROUP BY indexname, indisunique, indisprimary, amname, exprdef, attoptions;
            """ % target_oid_sql,
            [self.index_default_access_method, *params],
        )
        for index, columns, unique, primary, orders, type_, definition, options in cursor.fetchall():
            if index not in constraints:
                basic_index = (
                        type_ == self.index_default_access_method and
                        # '_btree' references
                        # django.contrib.postgres.indexes.BTreeIndex.suffix.
                        not index.endswith('_btree') and options is None
                )
                constraints[index] = {
                    "columns"    : columns if columns != [None] else [],
                    "orders"     : orders if orders != [None] else [],
                    "primary_key": primary,
                    "unique"     : unique,
                    "foreign_key": None,
                    "check"      : False,
                    "index"      : True,
                    "type"       : Index.suffix if basic_index else type_,
                    "definition" : definition,
                    "options"    : options,
                }
        return constraints

    # ------------------------------------------------------------------
    # Greenplum partition introspection
    # ------------------------------------------------------------------

    def is_partitioned(self, cursor, table_name):
        """
        Return ``True`` if *table_name* is a Greenplum-partitioned table.

        Works across Greenplum versions: Greenplum 7+ exposes native
        declarative partitioning via ``pg_partitioned_table`` (the classic
        ``pg_partitions`` view was removed), while Greenplum 6 only has the
        classic ``pg_partitions`` view.  As a last resort we look for child
        tables in ``pg_inherits``, which exists on every supported version.
        """
        # IMPORTANT: pick the query that matches the running backend instead of
        # probing both and swallowing the failure.  Referencing a catalog that
        # does not exist on this version (``pg_partitioned_table`` on GP6, or
        # ``pg_partitions`` on GP7) raises a DB error, and inside a transaction
        # that error *aborts the whole transaction* — every later introspection
        # query (including the ones the standard ``inspectdb`` runs right after)
        # then fails.  Gating on the feature flag keeps the transaction clean.
        schema, relname = self._parse_table_identifier(table_name)
        if not relname:
            return False
        schema_clause, params = self._schema_filter_sql(schema, relname)

        if self.connection.features.supports_table_partitions:
            # Greenplum 7+ (PostgreSQL 10+ native partitioning catalog).
            cursor.execute(
                """
                SELECT 1
                FROM pg_catalog.pg_partitioned_table pt
                JOIN pg_catalog.pg_class c ON c.oid = pt.partrelid
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relname = %%s
                  %s
                LIMIT 1
                """ % schema_clause,
                params,
            )
            if cursor.fetchone():
                return True
        else:
            # Greenplum 6 (classic partitioning catalog view).
            cursor.execute(
                """
                SELECT 1
                FROM pg_catalog.pg_partitions p
                JOIN pg_catalog.pg_namespace n ON n.nspname = p.schemaname
                WHERE p.tablename = %%s
                  %s
                LIMIT 1
                """ % schema_clause,
                params,
            )
            if cursor.fetchone():
                return True
        # Fallback: any inheritance children (classic partitions are children).
        # ``pg_inherits`` exists on every supported version, so this is safe to
        # run unconditionally.
        cursor.execute(
            """
            SELECT 1
            FROM pg_catalog.pg_inherits i
            JOIN pg_catalog.pg_class parent ON parent.oid = i.inhparent
            JOIN pg_catalog.pg_namespace n ON n.oid = parent.relnamespace
            WHERE parent.relname = %%s
              %s
            LIMIT 1
            """ % schema_clause,
            params,
        )
        return bool(cursor.fetchone())

    def get_partition_info(self, cursor, table_name):
        """
        Return partition configuration for *table_name* if it is a
        Greenplum-partitioned table, otherwise return ``None``.

        Accepts plain table names (``'orders'``), quoted identifiers, and
        schema-qualified names (``'dwh.orders'``, ``'"dwh"."orders"'``, or
        Django's ``'dwh"."orders'`` ``db_table`` convention).  Tables in
        non-default schemas are resolved even when ``search_path`` only
        includes ``"$user", public``, while visible tables in ``search_path``
        always take precedence.

        Return value is a dict suitable for reconstructing a
        ``RangePartition`` or ``ListPartition`` definition (or ``'type': 'hash'``
        for GP7 hash-partitioned tables):

        Range (automatic)::

            {
                'type': 'range',
                'column': 'order_date',
                'start': '2020-01-01',
                'end': '2026-01-01',
                'every': '1 month',
                'start_inclusive': True,
                'end_exclusive': True,
            }

        Range (manual named partitions)::

            {
                'type': 'range',
                'column': 'id',
                'partitions': [('p1', '1', '1000'), ...],
                'start_inclusive': True,
                'end_exclusive': True,
            }

        List::

            {
                'type': 'list',
                'column': 'region',
                'partitions': [('north', ['north', 'northeast']), ...],
            }

        Hash (Greenplum 7+)::

            {
                'type': 'hash',
                'column': 'id',
                'partitions': [('p0', {'modulus': 4, 'remainder': 0}), ...],
            }
        """
        # Gate strictly on ``supports_table_partitions`` so we never query a
        # catalog that does not exist on the running Greenplum version (which
        # would abort any enclosing transaction).
        if self.connection.features.supports_table_partitions:
            return self._get_partition_info_gp7(cursor, table_name)
        return self._get_partition_info_gp6(cursor, table_name)

    def _get_partition_info_gp6(self, cursor, table_name):
        """Reconstruct partition metadata from Greenplum 6 classic catalogs."""
        schema, relname = self._parse_table_identifier(table_name)
        if not relname:
            return None
        schema_clause, params = self._schema_filter_sql(schema, relname)

        cursor.execute(
            """
            SELECT
                c.oid,
                p.partitiontype,
                (
                    SELECT string_agg(
                        pc.columnname, ', ' ORDER BY pc.position_in_partition_key
                    )
                    FROM pg_catalog.pg_partition_columns pc
                    WHERE pc.schemaname = p.schemaname
                      AND pc.tablename = p.tablename
                      AND pc.partitionlevel = p.partitionlevel
                ) AS column_name,
                p.partitionname,
                p.partitionlistvalues,
                p.partitionrangestart,
                p.partitionrangeend,
                p.partitionstartinclusive,
                p.partitionendinclusive,
                p.partitioneveryclause,
                p.partitionisdefault
            FROM pg_catalog.pg_partitions p
            JOIN pg_catalog.pg_namespace n ON n.nspname = p.schemaname
            JOIN pg_catalog.pg_class c
                ON c.relname = p.tablename AND c.relnamespace = n.oid
            WHERE p.tablename = %%s
              %s
              AND p.partitionlevel = 0
            ORDER BY
                pg_catalog.pg_table_is_visible(c.oid) DESC,
                n.nspname ASC,
                p.partitionisdefault,
                p.partitionrank,
                p.partitionposition
            """ % schema_clause,
            params,
        )

        all_rows = cursor.fetchall()
        if not all_rows:
            return None

        target_oid = all_rows[0][0]
        all_rows = [row for row in all_rows if row[0] == target_oid]
        if not all_rows[0][2]:
            return None

        part_type = all_rows[0][1]   # 'range' or 'list'
        column    = all_rows[0][2]

        default_rows = [row for row in all_rows if row[10]]
        default_name = (
            default_rows[0][3]
            if default_rows and default_rows[0][3]
            else None
        )
        rows = [row for row in all_rows if not row[10]]

        if part_type == 'range':
            if not rows:
                result = {
                    'type'           : 'range',
                    'column'         : column,
                    'partitions'     : [],
                    'start_inclusive': True,
                    'end_exclusive'  : True,
                }
                if default_name:
                    result['default_partition'] = default_name
                return result

            start_inclusive = bool(rows[0][7])
            end_inclusive   = bool(rows[-1][8])
            every_clause    = rows[0][9]

            if every_clause:
                result = {
                    'type'           : 'range',
                    'column'         : column,
                    'start'          : self._clean_partition_value(rows[0][5]),
                    'end'            : self._clean_partition_value(rows[-1][6]),
                    'every'          : self._clean_every_value(every_clause),
                    'start_inclusive': start_inclusive,
                    'end_exclusive'  : not end_inclusive,
                }
            else:
                partitions = [
                    (
                        row[3],  # partitionname
                        self._clean_partition_value(row[5]),
                        self._clean_partition_value(row[6]),
                    )
                    for row in rows
                ]
                result = {
                    'type'           : 'range',
                    'column'         : column,
                    'partitions'     : partitions,
                    'start_inclusive': start_inclusive,
                    'end_exclusive'  : not end_inclusive,
                }
            if default_name:
                result['default_partition'] = default_name
            return result

        if part_type == 'list':
            partitions = [
                (row[3], self._parse_list_values(row[4]))
                for row in rows
            ]
            result = {
                'type'      : 'list',
                'column'    : column,
                'partitions': partitions,
            }
            if default_name:
                result['default_partition'] = default_name
            return result

        return None

    def _get_partition_info_gp7(self, cursor, table_name):
        """Reconstruct partition metadata from Greenplum 7+ native catalogs."""
        schema, relname = self._parse_table_identifier(table_name)
        if not relname:
            return None
        schema_clause, params = self._schema_filter_sql(schema, relname)

        cursor.execute(
            """
            SELECT
                parent.oid,
                pt.partstrat::text,
                pt.partnatts,
                a.attname AS column_name,
                pg_catalog.pg_get_partkeydef(parent.oid) AS partkeydef,
                child.relname AS child_relname,
                pg_catalog.pg_get_expr(child.relpartbound, child.oid) AS bound_expr
            FROM pg_catalog.pg_partitioned_table pt
            JOIN pg_catalog.pg_class parent ON parent.oid = pt.partrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = parent.relnamespace
            LEFT JOIN pg_catalog.pg_attribute a
                ON a.attrelid = parent.oid
               AND pt.partnatts = 1
               AND a.attnum = pt.partattrs[0]
            LEFT JOIN pg_catalog.pg_inherits i ON i.inhparent = parent.oid
            LEFT JOIN pg_catalog.pg_class child ON child.oid = i.inhrelid
            WHERE parent.relname = %%s
              %s
            ORDER BY
                pg_catalog.pg_table_is_visible(parent.oid) DESC,
                n.nspname ASC,
                child.oid ASC
            """ % schema_clause,
            params,
        )

        all_rows = cursor.fetchall()
        if not all_rows:
            return None

        target_oid = all_rows[0][0]
        all_rows = [row for row in all_rows if row[0] == target_oid]

        _, part_strat, part_natts, attname, partkeydef, _, _ = all_rows[0]
        if isinstance(part_strat, bytes):
            part_strat = part_strat.decode('ascii')

        column = (
            attname
            if part_natts == 1 and attname
            else self._extract_partkey_expr(partkeydef)
        )
        if not column:
            return None

        default_name = None
        rows = []
        for _, _, _, _, _, child_relname, bound_expr in all_rows:
            if not child_relname or not bound_expr:
                continue
            part_name = self._extract_gp_partition_name(relname, child_relname)
            if bound_expr == 'DEFAULT':
                default_name = part_name
            else:
                rows.append((part_name, bound_expr))

        if part_strat == 'r':
            partitions = []
            for part_name, bound_expr in rows:
                m = re.match(
                    r'^FOR VALUES FROM \((.*)\) TO \((.*)\)$',
                    bound_expr.strip(),
                    re.DOTALL,
                )
                if not m:
                    return None
                if part_natts and part_natts > 1:
                    start_val = tuple(self._parse_list_values(m.group(1)))
                    end_val = tuple(self._parse_list_values(m.group(2)))
                else:
                    start_val = self._clean_partition_value(m.group(1))
                    end_val = self._clean_partition_value(m.group(2))
                partitions.append((part_name, start_val, end_val))

            every = (
                self._infer_every_step(partitions)
                if (
                    part_natts == 1
                    and len(partitions) >= 2
                    and all(name.isdigit() for name, _, _ in partitions)
                )
                else None
            )
            if every is not None:
                result = {
                    'type'           : 'range',
                    'column'         : column,
                    'start'          : partitions[0][1],
                    'end'            : partitions[-1][2],
                    'every'          : every,
                    'start_inclusive': True,
                    'end_exclusive'  : True,
                }
            else:
                result = {
                    'type'           : 'range',
                    'column'         : column,
                    'partitions'     : partitions,
                    'start_inclusive': True,
                    'end_exclusive'  : True,
                }
            if default_name:
                result['default_partition'] = default_name
            return result

        if part_strat == 'l':
            partitions = []
            for part_name, bound_expr in rows:
                m = re.match(
                    r'^FOR VALUES IN \((.*)\)$',
                    bound_expr.strip(),
                    re.DOTALL,
                )
                if not m:
                    return None
                partitions.append((part_name, self._parse_list_values(m.group(1))))
            result = {
                'type'      : 'list',
                'column'    : column,
                'partitions': partitions,
            }
            if default_name:
                result['default_partition'] = default_name
            return result

        if part_strat == 'h':
            partitions = []
            for part_name, bound_expr in rows:
                m = re.match(
                    r'^FOR VALUES WITH \(modulus (\d+),\s*remainder (\d+)\)$',
                    bound_expr.strip(),
                    re.IGNORECASE,
                )
                if not m:
                    return None
                partitions.append((
                    part_name,
                    {'modulus': int(m.group(1)), 'remainder': int(m.group(2))},
                ))
            return {
                'type'      : 'hash',
                'column'    : column,
                'partitions': partitions,
            }

        return None

    # ------------------------------------------------------------------
    # Helpers for cleaning Greenplum catalog values
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_table_identifier(table_name):
        """Split *table_name* into ``(schema, relname)``.

        Supports plain names (``'orders'``), quoted names (``'"orders"'``),
        schema-qualified names (``'dwh.orders'``, ``'"dwh"."orders"'``), and
        Django's ``db_table = 'dwh"."orders'`` convention.
        """
        if not table_name:
            return None, ''
        s = table_name.strip()
        if '"."' in s:
            left, right = s.split('"."', 1)
            return left.strip('"'), right.strip('"')

        parts = []
        buf = []
        in_quotes = False
        i = 0
        while i < len(s):
            ch = s[i]
            if ch == '"':
                if in_quotes and i + 1 < len(s) and s[i + 1] == '"':
                    buf.append('"')
                    i += 2
                    continue
                in_quotes = not in_quotes
            elif ch == '.' and not in_quotes:
                parts.append(''.join(buf))
                buf = []
            else:
                buf.append(ch)
            i += 1
        parts.append(''.join(buf))
        if len(parts) == 2 and parts[0] and parts[1]:
            return parts[0], parts[1]
        return None, parts[-1]

    @staticmethod
    def _schema_filter_sql(schema, relname):
        """Return ``(where_fragment, params)`` for ``pg_namespace`` filtering."""
        if schema:
            return 'AND n.nspname = %s', [relname, schema]
        return (
            "AND n.nspname NOT IN ('pg_catalog', 'pg_toast', 'information_schema', 'gp_toolkit') "
            "AND n.nspname !~ '^pg_(toast_)?temp'",
            [relname],
        )

    @staticmethod
    def _extract_partkey_expr(partkeydef):
        """Extract the key expression from ``pg_get_partkeydef`` output.

        ``'RANGE (y, m)'`` → ``'y, m'``
        ``"RANGE (date_trunc('month'::text, ts))"`` → ``"date_trunc('month'::text, ts)"``
        """
        if not partkeydef:
            return None
        m = re.match(
            r'^(?:RANGE|LIST|HASH)\s*\((.*)\)$',
            partkeydef.strip(),
            re.IGNORECASE | re.DOTALL,
        )
        return m.group(1).strip() if m else partkeydef.strip()

    @staticmethod
    def _extract_gp_partition_name(table_name, child_relname):
        """Extract logical partition name from a Greenplum child table name."""
        prefix = '%s_1_prt_' % table_name
        if child_relname.startswith(prefix):
            return child_relname[len(prefix):]
        if '_1_prt_' in child_relname:
            return child_relname.split('_1_prt_', 1)[1]
        return child_relname

    @classmethod
    def _parse_iso_datetime(cls, value):
        """Parse an ISO timestamp string, normalising PostgreSQL ``+HH`` offsets."""
        if not isinstance(value, str):
            raise ValueError('Not a string')
        norm = re.sub(r'([+-]\d{2})$', r'\1:00', value.strip())
        return datetime.fromisoformat(norm)

    @classmethod
    def _infer_every_step(cls, partitions):
        """Infer a uniform EVERY step for contiguous unnamed range partitions."""
        for idx in range(len(partitions) - 1):
            if partitions[idx][2] != partitions[idx + 1][1]:
                return None

        # 1. Integer step
        try:
            int_steps = {
                int(end) - int(start)
                for _, start, end in partitions
            }
            if len(int_steps) == 1:
                step = int_steps.pop()
                if step > 0:
                    return step
        except (TypeError, ValueError):
            pass

        # 2. Exact ISO date step (months / years / days)
        if all(
            isinstance(start, str) and isinstance(end, str)
            and len(start) == 10 and len(end) == 10
            for _, start, end in partitions
        ):
            try:
                date_bounds = [
                    (date.fromisoformat(start), date.fromisoformat(end))
                    for _, start, end in partitions
                ]
            except (TypeError, ValueError):
                date_bounds = None
            if date_bounds:
                if all(s.day == e.day for s, e in date_bounds):
                    month_steps = {
                        (e.year - s.year) * 12 + (e.month - s.month)
                        for s, e in date_bounds
                    }
                    if len(month_steps) == 1:
                        months = month_steps.pop()
                        if months > 0:
                            if months % 12 == 0:
                                years = months // 12
                                return '1 year' if years == 1 else '%d years' % years
                            return '1 month' if months == 1 else '%d months' % months

                day_steps = {(e - s).days for s, e in date_bounds}
                if len(day_steps) == 1:
                    days = day_steps.pop()
                    if days > 0:
                        return '1 day' if days == 1 else '%d days' % days
                return None

        # 3. ISO timestamp / timestamptz step (years / months / days / hours / minutes / seconds)
        try:
            dt_bounds = [
                (cls._parse_iso_datetime(start), cls._parse_iso_datetime(end))
                for _, start, end in partitions
            ]
        except (TypeError, ValueError):
            return None

        if all(
            (s.day, s.hour, s.minute, s.second, s.microsecond)
            == (e.day, e.hour, e.minute, e.second, e.microsecond)
            for s, e in dt_bounds
        ):
            month_steps = {
                (e.year - s.year) * 12 + (e.month - s.month)
                for s, e in dt_bounds
            }
            if len(month_steps) == 1:
                months = month_steps.pop()
                if months > 0:
                    if months % 12 == 0:
                        years = months // 12
                        return '1 year' if years == 1 else '%d years' % years
                    return '1 month' if months == 1 else '%d months' % months

        if all(s.time() == e.time() for s, e in dt_bounds):
            day_steps = {(e.date() - s.date()).days for s, e in dt_bounds}
            if len(day_steps) == 1:
                days = day_steps.pop()
                if days > 0:
                    return '1 day' if days == 1 else '%d days' % days

        sec_steps = {(e - s).total_seconds() for s, e in dt_bounds}
        if len(sec_steps) == 1:
            secs = sec_steps.pop()
            if secs > 0 and secs.is_integer():
                secs = int(secs)
                if secs % 3600 == 0:
                    hours = secs // 3600
                    return '1 hour' if hours == 1 else '%d hours' % hours
                if secs % 60 == 0:
                    mins = secs // 60
                    return '1 minute' if mins == 1 else '%d minutes' % mins
                return '1 second' if secs == 1 else '%d seconds' % secs

        return None

    @staticmethod
    def _strip_type_cast(val):
        """Remove trailing PostgreSQL ``::typename`` cast (including modifiers)."""
        return re.sub(r'::[a-zA-Z0-9_ ]+(?:\([^)]*\))?$', '', val.strip()).strip()

    @classmethod
    def _clean_partition_value(cls, val):
        """Strip Greenplum type-cast annotations from a boundary value.

        ``'2020-01-01'::date``              →  ``'2020-01-01'``
        ``'north'::character varying(20)``  →  ``'north'``
        ``1::integer``                      →  ``'1'``
        """
        if val is None:
            return None
        val = cls._strip_type_cast(val)
        if val.startswith("'") and val.endswith("'") and len(val) >= 2:
            return val[1:-1].replace("''", "'")
        return val

    @classmethod
    def _clean_every_value(cls, every_val):
        """Normalise the EVERY clause string from pg_partitions.

        ``'1 month'::interval`` →  ``'1 month'``  (str)
        ``'1 mon'::interval``   →  ``'1 month'``  (str)
        ``'10'::integer``       →  ``10``           (int)
        """
        if every_val is None:
            return None
        val = cls._clean_partition_value(every_val)
        val = re.sub(
            r'\bmons?\b',
            lambda m: 'months' if m.group(0).endswith('s') else 'month',
            val,
        )
        try:
            return int(val)
        except ValueError:
            pass
        try:
            return float(val)
        except ValueError:
            pass
        return val

    @classmethod
    def _parse_list_values(cls, values_str):
        """Parse a Greenplum list-partition values string into a Python list.

        ``"'north'::character varying(20), 'northeast'::character varying(20)"``
            →  ``['north', 'northeast']``
        ``"1,2,3"``
            →  ``[1, 2, 3]``
        """
        if not values_str:
            return []

        tokens = []
        buf = []
        in_quotes = False
        paren_depth = 0
        i = 0
        s = values_str.strip()
        while i < len(s):
            ch = s[i]
            if ch == "'":
                if in_quotes and i + 1 < len(s) and s[i + 1] == "'":
                    buf.append("''")
                    i += 2
                    continue
                in_quotes = not in_quotes
                buf.append(ch)
            elif not in_quotes and ch == '(':
                paren_depth += 1
                buf.append(ch)
            elif not in_quotes and ch == ')' and paren_depth > 0:
                paren_depth -= 1
                buf.append(ch)
            elif not in_quotes and paren_depth == 0 and ch == ',':
                tokens.append(''.join(buf).strip())
                buf = []
            else:
                buf.append(ch)
            i += 1
        if buf:
            tokens.append(''.join(buf).strip())

        values = []
        for token in tokens:
            if not token:
                continue
            stripped = cls._strip_type_cast(token)
            if stripped.startswith("'") and stripped.endswith("'") and len(stripped) >= 2:
                values.append(stripped[1:-1].replace("''", "'"))
            else:
                try:
                    values.append(int(stripped))
                except ValueError:
                    try:
                        values.append(float(stripped))
                    except ValueError:
                        values.append(stripped)
        return values


    @staticmethod
    def build_partition(info: dict | None):
        if not info:
            return None

        kwargs = dict(info)
        part_type = kwargs.pop('type', None)
        cls = PARTITION_CLASSES.get(part_type)
        if cls is None:
            # Например, 'hash' в GP7 — отдельного класса HashPartition пока нет
            return None

        # У таблиц без дочерних партиций (или только с DEFAULT) partitions == [],
        # а конструкторы RangePartition/ListPartition требуют every или непустой partitions
        if 'every' not in kwargs and not kwargs.get('partitions'):
            return None

        return cls(**kwargs)
