"""The table-class side of the catalog: schemas, tables, types, sequences and synonyms.

Read-only. Every batch is one SELECT that starts with the tag /* azsqlcd:<name> */. The column
list of each result set stands in the docstring of the function that builds the batch; the tests
script a fake session with exactly these columns.

What the engine filters and what Python decides: the engine resolves the names of asked keys
(OBJECT_ID, TYPE_ID, SCHEMA_ID) and leaves out what Microsoft ships. Every other rule is decided
here on the rows (which index counts, which schema counts, what is outside the model), so that a
test can prove it.

Rules where the catalog cannot say what was declared:
  * Index and key options are in the model only when the catalog value is not the engine default.
    project_options() gives an option at the engine default the spelling of the declared object;
    a live option that is not the default stays, whether the declared object states it or not.
  * A column has a collation in the model only when it differs from the collation of the database.
  * A schema has an owner in the model only when the owner is not dbo.
  * A computed column is NOT NULL in the model when it is persisted and the catalog says it is not
    nullable. The engine may have derived that from the expression; declared again, it gives the
    same catalog row. Every other computed column has no nullability (None).
  * A constraint that the engine named gets the fixed name of the design and is listed in
    system_named. A capture never holds a name that the engine made. So the capture of a table
    cannot show that a recorded constraint has such a name now: drift reads system_named for
    that (A35; name_drift_property).

System-versioned temporal tables: a table with sys.tables.temporal_type = 2 is a Table with
Temporal (period columns from sys.periods, the name of the history table from history_table_id,
the retention). Its history table (temporal_type = 1) is no object of the model and is not
unsupported: the engine owns it. read_model lists it in history_tables. A period on a table that
is not system-versioned, and GENERATED ALWAYS of any other kind (ledger), stay outside the model.

Capture format 1 of a table-class object is a flat dict, property -> JSON value. A table has one
property for each column, each constraint and each index ('column [c]', 'constraint [n]',
'index [n]'), and 'columns', the column names without their order. So a difference names the
sub-object, and a live index or constraint that the stored capture does not hold takes no part in
a comparison (catalog.project_capture): it is an unmanaged sub-object. A system-versioned table has
the property 'temporal' (period columns, history table, retention), and each of its period columns
has 'generated_always' and, when hidden, 'is_hidden'. These are written only for such a table: the
capture of every other table is what it was before the tool knew temporal tables.

Dynamic data masking: a column with sys.columns.is_masked = 1 has Column.masked, the text of
sys.masked_columns.masking_function as the engine stores it, and its capture has the property
value 'masking_function'. A column without a mask has neither, so a mask that is removed, added
or changed outside the tool is a difference of 'column [c]'. A masked column of a table type
stays outside the model.

Partitioned tables and indexes: a heap or an index whose data space is a partition scheme
(sys.partition_schemes through sys.indexes.data_space_id) has a Partition: the name of the scheme and
the one partitioning column (sys.index_columns.partition_ordinal = 1). Table.on is the place of the
heap or of the clustered index. A key or an index of a partitioned table that is on a filegroup has
ON_PRIMARY, and on any other table None: the canonical states of the model. The scheme and its
function are not read: no boundary, no number of partitions, so SPLIT, MERGE and SWITCH change
neither the model nor a capture. The capture of a table has the property 'partition' (None, or
scheme and column), always there as 'heap_compression' is; the capture of a key or an index has
'partition' only when it is on a scheme, so the capture of every other index is what it was. The
model holds one compression for a heap or an index: an object whose partitions do not all have the
same compression stays outside the model. STATISTICS_INCREMENTAL is sys.stats.is_incremental of
the statistics of the index.
"""

from __future__ import annotations

import itertools
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable
from collections.abc import Sequence as Seq
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any

from azsqlcd import names
from azsqlcd.catalog import (
    ENGINE_SCHEMAS,
    KEY_CHUNK,
    MODULE_TYPES,
    flag,
    object_id_sql,
    schema_condition,
    type_list,
)
from azsqlcd.config import Scope, in_scope
from azsqlcd.errors import refused
from azsqlcd.lex import significant, tokenize
from azsqlcd.model import (
    ON_PRIMARY,
    AliasType,
    ChangeTracking,
    Check,
    Column,
    Computed,
    Constraint,
    DatabaseObject,
    DefaultConstraint,
    Expression,
    ExtendedProperty,
    ExternalDataSource,
    ExternalFileFormat,
    ExternalTable,
    ForeignKey,
    Identity,
    Index,
    KeyColumn,
    Model,
    ModelObject,
    Options,
    Partition,
    PartitionFunction,
    PartitionScheme,
    Place,
    PrimaryKey,
    Schema,
    Sequence,
    Synonym,
    Table,
    TableType,
    Temporal,
    TypeRef,
    Unique,
    builtin_shape,
    fold,
)
from azsqlcd.session import Session
from azsqlcd.state import SCHEMA, literal, rows

UNSUPPORTED = "UNSUPPORTED"
IDENTIFIER_MAX = 128  # sysname
# Schemas that every database has. None of them gets a schema file. dbo is always there for an
# object; an object in one of the others is outside the model.
BUILTIN_SCHEMAS = ENGINE_SCHEMAS | {fold("dbo")}
# The value of each model option when the statement does not write it.
OPTION_DEFAULTS = {
    "ALLOW_PAGE_LOCKS": "ON",
    "ALLOW_ROW_LOCKS": "ON",
    "DATA_COMPRESSION": "NONE",
    "FILLFACTOR": "0",  # 0 and 100 are one fill factor
    "IGNORE_DUP_KEY": "OFF",
    "OPTIMIZE_FOR_SEQUENTIAL_KEY": "OFF",
    "PAD_INDEX": "OFF",
    "STATISTICS_INCREMENTAL": "OFF",
    "STATISTICS_NORECOMPUTE": "OFF",
    "XML_COMPRESSION": "OFF",
}
# The same for the options of a columnstore index.
COLUMNSTORE_OPTION_DEFAULTS = {"COMPRESSION_DELAY": "0", "DATA_COMPRESSION": "COLUMNSTORE"}
_COMPRESSION = {0: "NONE", 1: "ROW", 2: "PAGE"}  # sys.partitions.data_compression of a rowstore
_ROWSTORE = (1, 2)  # sys.indexes.type: clustered, nonclustered. 0 is a heap
_COLUMNSTORE = (5, 6)  # clustered columnstore, nonclustered columnstore; all others are outside the model
_COLUMNSTORE_COMPRESSION = {3: "COLUMNSTORE", 4: "COLUMNSTORE_ARCHIVE"}  # sys.partitions.data_compression
_HISTORY, _VERSIONED = 1, 2  # sys.tables.temporal_type; 0 is a table that is not temporal
_GENERATED = {0: None, 1: "ROW_START", 2: "ROW_END"}  # sys.columns.generated_always_type; others: ledger
# sys.tables.history_retention_period_unit -> the unit of the model; -1 is INFINITE
_RETENTION_UNITS = {3: "DAYS", 4: "WEEKS", 5: "MONTHS", 6: "YEARS"}

type Rows = list[tuple[Any, ...]]


@dataclass(frozen=True)
class SystemNamed:
    """A constraint that the engine named, and the name that the files give it."""

    table_key: str
    kind: str  # DEFAULT | CHECK | PRIMARY KEY | UNIQUE | FOREIGN KEY
    live_name: str
    fixed_name: str


@dataclass(frozen=True)
class Unsupported:
    """An object that is left unmanaged. reason holds names and catalog words, never expression text."""

    object_key: str
    code: str
    reason: str


@dataclass(frozen=True)
class CatalogRead:
    model: Model
    captures: dict[str, dict[str, Any]]  # key of the model -> capture format 1
    system_named: tuple[SystemNamed, ...]
    unsupported: tuple[Unsupported, ...]  # not in the model, no capture
    # (key of a history table, key of its current table). The engine owns a history table: it is
    # not in the model, has no capture and is not unsupported.
    history_tables: tuple[tuple[str, str], ...] = ()
    # with a scope: the keys of the external tables of its schemas. Skipped by their type: not in
    # the model, not unsupported, no column read. Without a scope an external table is unsupported
    external_tables: tuple[str, ...] = ()


class _Reject(ValueError):
    """The object has a property that the model cannot hold. The message is the reason."""


type _Built = tuple[ModelObject, dict[str, Any], list[SystemNamed]]  # object, capture, engine-made names
type _Keyed = PrimaryKey | Unique | Index


# ------------------------------------------------------------------ scope of one round of queries
@dataclass(frozen=True)
class _Scope:
    """What the queries read: every user object, or the objects of asked keys (id expressions).

    managed: everything only, the [scope] of the read. The schemas that it cannot use are not read,
    and the columns, constraints and indexes of an external table are not read.
    """

    everything: bool
    tables: tuple[str, ...] = ()
    types: tuple[str, ...] = ()
    sequences: tuple[str, ...] = ()
    synonyms: tuple[str, ...] = ()
    schemas: tuple[str, ...] = ()
    partition_functions: tuple[str, ...] = ()
    partition_schemes: tuple[str, ...] = ()
    external_data_sources: tuple[str, ...] = ()
    external_file_formats: tuple[str, ...] = ()
    external_tables: tuple[str, ...] = ()
    managed: Scope | None = None
    include_extended: bool = False


def _scopes(
    keys: Collection[str] | None, managed: Scope | None = None, *, include_extended: bool = False
) -> list[_Scope]:
    if keys is None:
        return [_Scope(True, managed=managed, include_extended=include_extended)]
    scopes: list[_Scope] = []
    for chunk in itertools.batched(sorted(set(keys)), KEY_CHUNK):
        ids: dict[str, list[str]] = defaultdict(list)
        for key in chunk:
            kind, schema, name = names.parse_object_key(key)
            if kind == "SCHEMA":
                ids[kind].append(f"SCHEMA_ID({literal(name)})")
            elif kind in names.DATABASE_SCOPED_KINDS:
                ids[kind].append(literal(name))
            elif kind == "TYPE" and schema is not None:
                ids[kind].append(f"TYPE_ID({literal(names.qualified(schema, name))})")
            elif kind in names.TABLE_CLASS_KINDS:
                ids[kind].append(object_id_sql(key))
            else:
                raise ValueError(f"not the key of a table-class object: {key!r}")
        scopes.append(
            _Scope(
                False,
                tuple(ids["TABLE"]),
                tuple(ids["TYPE"]),
                tuple(ids["SEQUENCE"]),
                tuple(ids["SYNONYM"]),
                tuple(ids["SCHEMA"]),
                tuple(ids["PARTITION_FUNCTION"]),
                tuple(ids["PARTITION_SCHEME"]),
                tuple(ids["EXTERNAL_DATA_SOURCE"]),
                tuple(ids["EXTERNAL_FILE_FORMAT"]),
                tuple(ids["EXTERNAL_TABLE"]),
                include_extended=include_extended,
            )
        )
    return scopes


def _in(column: str, ids: Seq[str]) -> str:
    return f"{column} IN ({', '.join(ids)})" if ids else "1 = 0"


def _within(scope: _Scope, column: str) -> str:
    """' AND <condition>' that keeps a read of everything in the schemas of its [scope]; '' else."""
    condition = schema_condition(column, scope.managed) if scope.everything else None
    return "" if condition is None else f" AND {condition}"


def _parents(scope: _Scope) -> str:
    """FROM item p ([object_id]): the tables and the table types of the scope.

    The columns, constraints and indexes of a table type hang on its type_table_object_id. With a
    [scope] an external table is no parent: what hangs on it is never read.
    """
    tables = "t.[is_ms_shipped] = 0" if scope.everything else _in("t.[object_id]", scope.tables)
    types = "tt.[is_user_defined] = 1" if scope.everything else _in("tt.[user_type_id]", scope.types)
    if scope.everything and scope.managed is not None:
        tables += " AND t.[is_external] = 0"
    tables += _within(scope, "t.[schema_id]")
    types += _within(scope, "tt.[schema_id]")
    return (
        f"(SELECT t.[object_id] FROM sys.tables AS t WHERE {tables} UNION ALL "
        f"SELECT tt.[type_table_object_id] FROM sys.table_types AS tt WHERE {types}) AS p ([object_id])"
    )


def _has_tabulars(scope: _Scope) -> bool:
    return scope.everything or bool(scope.tables or scope.types)


# ------------------------------------------------------------------ the queries
def _schemas_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_schemas. One row for each schema:
    (name, owner_name or NULL when the principal cannot be seen, module_count).

    module_count = views, procedures, functions and DML triggers in the schema that Microsoft did
    not ship. Every schema is returned; this module decides which one counts.
    """
    if not (scope.everything or scope.schemas):
        return None
    where = "" if scope.everything else f" WHERE {_in('s.[schema_id]', scope.schemas)}"
    if _within(scope, "s.[schema_id]"):
        where = f" WHERE {_within(scope, 's.[schema_id]').removeprefix(' AND ')}"
    return (
        "/* azsqlcd:read_schemas */ SELECT s.[name], dp.[name], "
        "(SELECT COUNT(*) FROM sys.objects AS o WHERE o.[schema_id] = s.[schema_id] "
        f"AND o.[is_ms_shipped] = 0 AND o.[type] IN ({type_list(*names.MODULE_KINDS)})) "
        "FROM sys.schemas AS s "
        f"LEFT JOIN sys.database_principals AS dp ON dp.[principal_id] = s.[principal_id]{where};"
    )


def _tabulars_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_tabulars. One row for each table and each table type:
    (object_id, kind 'TABLE' | 'TYPE', schema_name, name, temporal_type, ledger_type,
    is_memory_optimized, is_node, is_edge, is_external, has_fulltext_index, history_schema,
    history_table, history_retention_period, history_retention_period_unit, period_start_column,
    period_end_column, current_schema, current_table).

    object_id of a table type is its type_table_object_id. temporal_type: 0 not temporal, 1 a
    history table, 2 system-versioned. history_schema and history_table (sys.tables.history_table_id)
    are NULL for a table that is not system-versioned. history_retention_period_unit: -1 infinite,
    3 day, 4 week, 5 month, 6 year. period_start_column and period_end_column are the columns of
    the SYSTEM_TIME period of sys.periods, NULL for a table without one. current_schema and
    current_table name the table whose history table this table is, else NULL. All eight are NULL
    for a table type.
    """
    if not _has_tabulars(scope):
        return None
    tables = "t.[is_ms_shipped] = 0" if scope.everything else _in("t.[object_id]", scope.tables)
    types = "tt.[is_user_defined] = 1" if scope.everything else _in("tt.[user_type_id]", scope.types)
    tables += _within(scope, "t.[schema_id]")
    types += _within(scope, "tt.[schema_id]")
    return (
        "/* azsqlcd:read_tabulars */ SELECT t.[object_id], N'TABLE', s.[name], t.[name], "
        "t.[temporal_type], t.[ledger_type], t.[is_memory_optimized], t.[is_node], t.[is_edge], "
        "t.[is_external], CASE WHEN EXISTS (SELECT 1 FROM sys.fulltext_indexes AS f "
        "WHERE f.[object_id] = t.[object_id]) THEN 1 ELSE 0 END, "
        "hs.[name], ht.[name], t.[history_retention_period], t.[history_retention_period_unit], "
        "ps.[name], pe.[name], cs.[name], ct.[name] "
        "FROM sys.tables AS t JOIN sys.schemas AS s ON s.[schema_id] = t.[schema_id] "
        "LEFT JOIN sys.tables AS ht ON ht.[object_id] = t.[history_table_id] "
        "LEFT JOIN sys.schemas AS hs ON hs.[schema_id] = ht.[schema_id] "
        "LEFT JOIN sys.periods AS pd ON pd.[object_id] = t.[object_id] AND pd.[period_type] = 1 "
        "LEFT JOIN sys.columns AS ps "
        "ON ps.[object_id] = pd.[object_id] AND ps.[column_id] = pd.[start_column_id] "
        "LEFT JOIN sys.columns AS pe "
        "ON pe.[object_id] = pd.[object_id] AND pe.[column_id] = pd.[end_column_id] "
        "LEFT JOIN sys.tables AS ct ON ct.[history_table_id] = t.[object_id] "
        "LEFT JOIN sys.schemas AS cs ON cs.[schema_id] = ct.[schema_id] "
        f"WHERE {tables} "
        "UNION ALL SELECT tt.[type_table_object_id], N'TYPE', s.[name], tt.[name], 0, 0, "
        "tt.[is_memory_optimized], 0, 0, 0, 0, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL "
        "FROM sys.table_types AS tt JOIN sys.schemas AS s ON s.[schema_id] = tt.[schema_id] "
        f"WHERE {types};"
    )


def _columns_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_columns. One row for each column of a table or table type:
    (object_id, column_id, name, type_schema, type_name, type_is_user_defined, type_is_assembly,
    max_length, precision, scale, is_nullable, collation_name, is_identity, seed_value,
    increment_value, identity_not_for_replication, is_computed, definition, is_persisted, is_sparse,
    is_column_set, is_masked, encryption_type, is_rowguidcol, is_filestream, generated_always_type,
    is_hidden, xml_collection_id, masking_function).

    collation_name is NULL when it is the collation of the database. seed_value and
    increment_value are sql_variant in the catalog and come as decimal(38, 0). The identity
    columns are NULL for a column without IDENTITY; definition and is_persisted are NULL for a
    column that is not computed. generated_always_type: 0 not generated, 1 AS ROW START,
    2 AS ROW END; every other value is a ledger column. masking_function is the text of
    sys.masked_columns for a column with dynamic data masking (is_masked = 1) and NULL for every
    other column.
    """
    if not _has_tabulars(scope):
        return None
    return (
        "/* azsqlcd:read_columns */ SELECT c.[object_id], c.[column_id], c.[name], ts.[name], ty.[name], "
        "ty.[is_user_defined], ty.[is_assembly_type], c.[max_length], c.[precision], c.[scale], "
        "c.[is_nullable], CASE WHEN c.[collation_name] <> "
        "CAST(DATABASEPROPERTYEX(DB_NAME(), N'Collation') AS nvarchar(128)) THEN c.[collation_name] END, "
        "c.[is_identity], CAST(ic.[seed_value] AS decimal(38, 0)), "
        "CAST(ic.[increment_value] AS decimal(38, 0)), ic.[is_not_for_replication], c.[is_computed], "
        "cc.[definition], cc.[is_persisted], c.[is_sparse], c.[is_column_set], c.[is_masked], "
        "c.[encryption_type], c.[is_rowguidcol], c.[is_filestream], c.[generated_always_type], "
        "c.[is_hidden], c.[xml_collection_id], mc.[masking_function] "
        f"FROM {_parents(scope)} JOIN sys.columns AS c ON c.[object_id] = p.[object_id] "
        "JOIN sys.types AS ty ON ty.[user_type_id] = c.[user_type_id] "
        "JOIN sys.schemas AS ts ON ts.[schema_id] = ty.[schema_id] "
        "LEFT JOIN sys.identity_columns AS ic "
        "ON ic.[object_id] = c.[object_id] AND ic.[column_id] = c.[column_id] "
        "LEFT JOIN sys.computed_columns AS cc "
        "ON cc.[object_id] = c.[object_id] AND cc.[column_id] = c.[column_id] "
        "LEFT JOIN sys.masked_columns AS mc "
        "ON mc.[object_id] = c.[object_id] AND mc.[column_id] = c.[column_id];"
    )


def _defaults_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_defaults. One row for each DEFAULT constraint:
    (parent_object_id, parent_column_id, name, definition, is_system_named).
    """
    if not _has_tabulars(scope):
        return None
    return (
        "/* azsqlcd:read_defaults */ SELECT d.[parent_object_id], d.[parent_column_id], d.[name], "
        f"d.[definition], d.[is_system_named] FROM {_parents(scope)} "
        "JOIN sys.default_constraints AS d ON d.[parent_object_id] = p.[object_id];"
    )


def _checks_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_checks. One row for each CHECK constraint:
    (parent_object_id, name, definition, is_system_named, is_disabled, is_not_trusted,
    is_not_for_replication).
    """
    if not _has_tabulars(scope):
        return None
    return (
        "/* azsqlcd:read_checks */ SELECT k.[parent_object_id], k.[name], k.[definition], "
        "k.[is_system_named], k.[is_disabled], k.[is_not_trusted], k.[is_not_for_replication] "
        f"FROM {_parents(scope)} JOIN sys.check_constraints AS k ON k.[parent_object_id] = p.[object_id];"
    )


def _indexes_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_indexes. One row for each row of sys.indexes, the heap included:
    (object_id, index_id, name, type, type_desc, is_unique, is_primary_key, is_unique_constraint,
    constraint_is_system_named, is_hypothetical, auto_created, has_filter, filter_definition,
    fill_factor, is_padded, ignore_dup_key, allow_row_locks, allow_page_locks,
    optimize_for_sequential_key, no_recompute, is_disabled, data_space_type, partition_count,
    data_compression, xml_compression, compression_delay, partition_scheme, is_incremental,
    compression_kinds).

    name is NULL for a heap. constraint_is_system_named is NULL for an index that is not the
    index of a PRIMARY KEY or UNIQUE constraint. no_recompute and is_incremental (sys.stats) and
    data_space_type (sys.data_spaces.type: FG, PS, ...) can be NULL. partition_count,
    data_compression (the highest of the partitions) and xml_compression come from sys.partitions;
    the last two are NULL when the index has no partition row. partition_scheme is the name of the
    partition scheme (sys.partition_schemes) that is the data space of the heap or index, NULL on a
    filegroup. compression_kinds is the number of different (data_compression, xml_compression)
    among its partitions: above 1 when the partitions do not all have the same compression.
    """
    if not _has_tabulars(scope):
        return None
    partitions = (
        "FROM sys.partitions AS pt WHERE pt.[object_id] = i.[object_id] AND pt.[index_id] = i.[index_id]"
    )
    return (
        "/* azsqlcd:read_indexes */ SELECT i.[object_id], i.[index_id], i.[name], i.[type], i.[type_desc], "
        "i.[is_unique], i.[is_primary_key], i.[is_unique_constraint], kc.[is_system_named], "
        "i.[is_hypothetical], i.[auto_created], i.[has_filter], i.[filter_definition], i.[fill_factor], "
        "i.[is_padded], i.[ignore_dup_key], i.[allow_row_locks], i.[allow_page_locks], "
        "i.[optimize_for_sequential_key], st.[no_recompute], i.[is_disabled], ds.[type], "
        f"(SELECT COUNT(*) {partitions}), (SELECT MAX(pt.[data_compression]) {partitions}), "
        f"(SELECT MAX(CAST(pt.[xml_compression] AS int)) {partitions}), i.[compression_delay], "
        "sch.[name], st.[is_incremental], "
        f"(SELECT COUNT(*) FROM (SELECT DISTINCT pt.[data_compression], pt.[xml_compression] {partitions}) "
        "AS kinds) "
        f"FROM {_parents(scope)} JOIN sys.indexes AS i ON i.[object_id] = p.[object_id] "
        "LEFT JOIN sys.key_constraints AS kc "
        "ON kc.[parent_object_id] = i.[object_id] AND kc.[unique_index_id] = i.[index_id] "
        "LEFT JOIN sys.stats AS st ON st.[object_id] = i.[object_id] AND st.[stats_id] = i.[index_id] "
        "LEFT JOIN sys.data_spaces AS ds ON ds.[data_space_id] = i.[data_space_id] "
        "LEFT JOIN sys.partition_schemes AS sch ON sch.[data_space_id] = i.[data_space_id];"
    )


def _index_columns_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_index_columns. One row for each column of an index:
    (object_id, index_id, key_ordinal, index_column_id, is_descending_key, is_included_column,
    column_name, column_store_order_ordinal, partition_ordinal). key_ordinal is 0 for a column
    that is not a key column. column_store_order_ordinal is above 0 for an ORDER column of a
    columnstore index. partition_ordinal is 1 for the partitioning column of a heap (index_id 0)
    or an index on a partition scheme and 0 for every other column. The engine adds the
    partitioning column to an index that does not hold it: that row has key_ordinal 0 and is no
    included column, and it is no column of the index in the model.
    """
    if not _has_tabulars(scope):
        return None
    return (
        "/* azsqlcd:read_index_columns */ SELECT ic.[object_id], ic.[index_id], ic.[key_ordinal], "
        "ic.[index_column_id], ic.[is_descending_key], ic.[is_included_column], c.[name], "
        "ic.[column_store_order_ordinal], ic.[partition_ordinal] "
        f"FROM {_parents(scope)} JOIN sys.index_columns AS ic ON ic.[object_id] = p.[object_id] "
        "JOIN sys.columns AS c ON c.[object_id] = ic.[object_id] AND c.[column_id] = ic.[column_id];"
    )


def _foreign_keys_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_foreign_keys. One row for each column of a FOREIGN KEY constraint:
    (parent_object_id, name, is_system_named, referenced_schema, referenced_table,
    delete_referential_action_desc, update_referential_action_desc, is_disabled, is_not_trusted,
    is_not_for_replication, constraint_column_id, column_name, referenced_column_name).

    The action is NO_ACTION, CASCADE, SET_NULL or SET_DEFAULT.
    """
    if not _has_tabulars(scope):
        return None
    return (
        "/* azsqlcd:read_foreign_keys */ SELECT fk.[parent_object_id], fk.[name], fk.[is_system_named], "
        "rs.[name], rt.[name], fk.[delete_referential_action_desc], fk.[update_referential_action_desc], "
        "fk.[is_disabled], fk.[is_not_trusted], fk.[is_not_for_replication], fkc.[constraint_column_id], "
        "pc.[name], rc.[name] "
        f"FROM {_parents(scope)} JOIN sys.foreign_keys AS fk ON fk.[parent_object_id] = p.[object_id] "
        "JOIN sys.objects AS rt ON rt.[object_id] = fk.[referenced_object_id] "
        "JOIN sys.schemas AS rs ON rs.[schema_id] = rt.[schema_id] "
        "JOIN sys.foreign_key_columns AS fkc ON fkc.[constraint_object_id] = fk.[object_id] "
        "JOIN sys.columns AS pc "
        "ON pc.[object_id] = fkc.[parent_object_id] AND pc.[column_id] = fkc.[parent_column_id] "
        "JOIN sys.columns AS rc "
        "ON rc.[object_id] = fkc.[referenced_object_id] AND rc.[column_id] = fkc.[referenced_column_id];"
    )


def _alias_types_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_alias_types. One row for each user-defined type that is not a table type:
    (schema_name, name, base_type_name, is_assembly_type, max_length, precision, scale, is_nullable).

    base_type_name is the built-in type whose user_type_id is the system_type_id of the type;
    NULL for a CLR type.
    """
    if not (scope.everything or scope.types):
        return None
    where = (
        _within(scope, "ty.[schema_id]")
        if scope.everything
        else f" AND {_in('ty.[user_type_id]', scope.types)}"
    )
    return (
        "/* azsqlcd:read_alias_types */ SELECT s.[name], ty.[name], bt.[name], ty.[is_assembly_type], "
        "ty.[max_length], ty.[precision], ty.[scale], ty.[is_nullable] "
        "FROM sys.types AS ty JOIN sys.schemas AS s ON s.[schema_id] = ty.[schema_id] "
        "LEFT JOIN sys.types AS bt ON bt.[user_type_id] = ty.[system_type_id] "
        f"WHERE ty.[is_user_defined] = 1 AND ty.[is_table_type] = 0{where};"
    )


def _sequences_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_sequences. One row for each sequence:
    (schema_name, name, type_schema, type_name, type_is_user_defined, precision, scale, start_value,
    increment, minimum_value, maximum_value, is_cycling, is_cached, cache_size).

    The four values are sql_variant in the catalog and come as decimal(38, 0). cache_size is NULL
    for NO CACHE and for the cache size of the engine.
    """
    if not (scope.everything or scope.sequences):
        return None
    where = "q.[is_ms_shipped] = 0" if scope.everything else _in("q.[object_id]", scope.sequences)
    where += _within(scope, "q.[schema_id]")
    return (
        "/* azsqlcd:read_sequences */ SELECT s.[name], q.[name], ts.[name], ty.[name], ty.[is_user_defined], "
        "q.[precision], q.[scale], CAST(q.[start_value] AS decimal(38, 0)), "
        "CAST(q.[increment] AS decimal(38, 0)), CAST(q.[minimum_value] AS decimal(38, 0)), "
        "CAST(q.[maximum_value] AS decimal(38, 0)), q.[is_cycling], q.[is_cached], q.[cache_size] "
        "FROM sys.sequences AS q JOIN sys.schemas AS s ON s.[schema_id] = q.[schema_id] "
        "JOIN sys.types AS ty ON ty.[user_type_id] = q.[user_type_id] "
        f"JOIN sys.schemas AS ts ON ts.[schema_id] = ty.[schema_id] WHERE {where};"
    )


def _synonyms_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_synonyms. One row for each synonym: (schema_name, name, base_object_name)."""
    if not (scope.everything or scope.synonyms):
        return None
    where = "y.[is_ms_shipped] = 0" if scope.everything else _in("y.[object_id]", scope.synonyms)
    where += _within(scope, "y.[schema_id]")
    return (
        "/* azsqlcd:read_synonyms */ SELECT s.[name], y.[name], y.[base_object_name] "
        f"FROM sys.synonyms AS y JOIN sys.schemas AS s ON s.[schema_id] = y.[schema_id] WHERE {where};"
    )


def _partition_functions_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_partition_functions. One row per boundary (or one NULL boundary row if empty):
    (name, type_name, max_length, precision, scale, boundary_value_on_right, boundary_id, value)."""
    if not ((scope.everything and scope.include_extended) or scope.partition_functions):
        return None
    where = (
        "pf.[is_system] = 0"
        if scope.everything
        else f"pf.[is_system] = 0 AND {_in('pf.[name]', scope.partition_functions)}"
    )
    return (
        "/* azsqlcd:read_partition_functions */ SELECT pf.[name], ty.[name], pp.[max_length], "
        "pp.[precision], pp.[scale], pf.[boundary_value_on_right], rv.[boundary_id], "
        "CAST(rv.[value] AS nvarchar(4000)) "
        "FROM sys.partition_functions AS pf "
        "JOIN sys.partition_parameters AS pp "
        "ON pp.[function_id] = pf.[function_id] AND pp.[parameter_id] = 1 "
        "JOIN sys.types AS ty "
        "ON ty.[system_type_id] = pp.[system_type_id] AND ty.[user_type_id] = pp.[user_type_id] "
        "LEFT JOIN sys.partition_range_values AS rv "
        "ON rv.[function_id] = pf.[function_id] AND rv.[parameter_id] = 1 "
        f"WHERE {where} ORDER BY pf.[name], rv.[boundary_id];"
    )


def _partition_schemes_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_partition_schemes. One row per destination filegroup:
    (name, function_name, destination_id, filegroup_name)."""
    if not ((scope.everything and scope.include_extended) or scope.partition_schemes):
        return None
    where = (
        "ps.[is_system] = 0"
        if scope.everything
        else f"ps.[is_system] = 0 AND {_in('ps.[name]', scope.partition_schemes)}"
    )
    return (
        "/* azsqlcd:read_partition_schemes */ SELECT ps.[name], pf.[name], dds.[destination_id], fg.[name] "
        "FROM sys.partition_schemes AS ps "
        "JOIN sys.partition_functions AS pf ON pf.[function_id] = ps.[function_id] "
        "JOIN sys.destination_data_spaces AS dds ON dds.[partition_scheme_id] = ps.[data_space_id] "
        "JOIN sys.data_spaces AS fg ON fg.[data_space_id] = dds.[data_space_id] "
        f"WHERE {where} AND dds.[destination_id] <= pf.[fanout] ORDER BY ps.[name], dds.[destination_id];"
    )


def _external_data_sources_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_external_data_sources. One row per external data source:
    (name, type_desc, location, database_name, credential_name, shard_map_name, pushdown)."""
    if not ((scope.everything and scope.include_extended) or scope.external_data_sources):
        return None
    where = "" if scope.everything else f" WHERE {_in('eds.[name]', scope.external_data_sources)}"
    return (
        "/* azsqlcd:read_external_data_sources */ SELECT eds.[name], eds.[type_desc], eds.[location], "
        "eds.[database_name], cred.[name], eds.[shard_map_name], eds.[pushdown] "
        "FROM sys.external_data_sources AS eds "
        "LEFT JOIN sys.database_scoped_credentials AS cred ON cred.[credential_id] = eds.[credential_id]"
        f"{where} ORDER BY eds.[name];"
    )


def _external_file_formats_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_external_file_formats. One row per external file format:
    (name, format_type, field_terminator, string_delimiter, date_format, use_type_default,
    serde_method, row_terminator, encoding, data_compression)."""
    if not ((scope.everything and scope.include_extended) or scope.external_file_formats):
        return None
    where = "" if scope.everything else f" WHERE {_in('eff.[name]', scope.external_file_formats)}"
    return (
        "/* azsqlcd:read_external_file_formats */ SELECT eff.[name], eff.[format_type], "
        "eff.[field_terminator], eff.[string_delimiter], eff.[date_format], eff.[use_type_default], "
        "eff.[serde_method], eff.[row_terminator], eff.[encoding], eff.[data_compression] "
        f"FROM sys.external_file_formats AS eff{where} ORDER BY eff.[name];"
    )


def _external_tables_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_external_tables. One row per external table:
    (object_id, schema_name, name, data_source_name, remote_schema, remote_object, location,
    file_format_name, reject_type, reject_value, reject_sample_value)."""
    if not ((scope.everything and scope.include_extended) or scope.external_tables):
        return None
    where = "et.[is_ms_shipped] = 0" if scope.everything else _in("et.[object_id]", scope.external_tables)
    where += _within(scope, "et.[schema_id]")
    return (
        "/* azsqlcd:read_external_tables */ SELECT et.[object_id], s.[name], et.[name], eds.[name], "
        "et.[remote_schema_name], et.[remote_object_name], et.[location], eff.[name], et.[reject_type], "
        "et.[reject_value], et.[reject_sample_value] "
        "FROM sys.external_tables AS et "
        "JOIN sys.schemas AS s ON s.[schema_id] = et.[schema_id] "
        "JOIN sys.external_data_sources AS eds ON eds.[data_source_id] = et.[data_source_id] "
        "LEFT JOIN sys.external_file_formats AS eff ON eff.[file_format_id] = et.[file_format_id] "
        f"WHERE {where} ORDER BY s.[name], et.[name];"
    )


def _external_columns_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_external_columns. One row per column of an external table:
    (object_id, column_id, name, type_schema, type_name, type_is_user_defined, type_is_assembly,
    max_length, precision, scale, is_nullable, collation_name)."""
    if not ((scope.everything and scope.include_extended) or scope.external_tables):
        return None
    where = "et.[is_ms_shipped] = 0" if scope.everything else _in("et.[object_id]", scope.external_tables)
    where += _within(scope, "et.[schema_id]")
    return (
        "/* azsqlcd:read_external_columns */ SELECT c.[object_id], c.[column_id], c.[name], "
        "ts.[name], ty.[name], ty.[is_user_defined], ty.[is_assembly_type], c.[max_length], "
        "c.[precision], c.[scale], c.[is_nullable], c.[collation_name] "
        "FROM sys.columns AS c "
        "JOIN sys.external_tables AS et ON et.[object_id] = c.[object_id] "
        "JOIN sys.types AS ty ON ty.[user_type_id] = c.[user_type_id] "
        "JOIN sys.schemas AS ts ON ts.[schema_id] = ty.[schema_id] "
        f"WHERE {where} ORDER BY c.[object_id], c.[column_id];"
    )


def _partition_compressions_sql(object_ids: Collection[int]) -> str:
    """Tag azsqlcd:read_partition_compressions. One row per partition for objects with mixed compression:
    (object_id, index_id, partition_number, data_compression)."""
    ids = ", ".join(str(int(oid)) for oid in sorted(set(object_ids)))
    return (
        "/* azsqlcd:read_partition_compressions */ SELECT p.[object_id], p.[index_id], "
        "p.[partition_number], p.[data_compression] "
        f"FROM sys.partitions AS p WHERE p.[object_id] IN ({ids}) "
        "ORDER BY p.[object_id], p.[index_id], p.[partition_number];"
    )


# query name -> (the batch for a scope, the number of columns of its result set)
_QUERIES: dict[str, tuple[Callable[[_Scope], str | None], int]] = {
    "schemas": (_schemas_sql, 3),
    "tabulars": (_tabulars_sql, 19),
    "columns": (_columns_sql, 29),
    "defaults": (_defaults_sql, 5),
    "checks": (_checks_sql, 7),
    "indexes": (_indexes_sql, 29),
    "index_columns": (_index_columns_sql, 9),
    "foreign_keys": (_foreign_keys_sql, 13),
    "alias_types": (_alias_types_sql, 8),
    "sequences": (_sequences_sql, 14),
    "synonyms": (_synonyms_sql, 3),
}


def _change_tracking_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_change_tracking. One row per change-tracked table:
    (object_id, is_track_columns_updated_on)."""
    if not (scope.include_extended and (scope.everything or scope.tables)):
        return None
    where = "t.[is_ms_shipped] = 0" if scope.everything else _in("t.[object_id]", scope.tables)
    where += _within(scope, "t.[schema_id]")
    return (
        "/* azsqlcd:read_change_tracking */ SELECT ct.[object_id], ct.[is_track_columns_updated_on] "
        "FROM sys.change_tracking_tables AS ct "
        f"JOIN sys.tables AS t ON t.[object_id] = ct.[object_id] WHERE {where};"
    )


def _extended_properties_sql(scope: _Scope) -> str | None:
    """Tag azsqlcd:read_extended_properties. One row per extended property on a table-class object:
    (kind, schema_name, object_name, level2_type, level2_name, prop_name, prop_value)."""
    has_any = (
        scope.everything
        or scope.tables
        or scope.schemas
        or scope.types
        or scope.sequences
        or scope.synonyms
        or scope.external_tables
    )
    if not (scope.include_extended and has_any):
        return None
    schema_where = "" if scope.everything else f" AND {_in('s.[schema_id]', scope.schemas)}"
    schema_where += _within(scope, "s.[schema_id]")
    obj_ids = (*scope.tables, *scope.sequences, *scope.synonyms, *scope.external_tables)
    obj_where = "o.[is_ms_shipped] = 0" if scope.everything else _in("o.[object_id]", obj_ids)
    obj_where += _within(scope, "o.[schema_id]")
    tbl_where = "pt.[is_ms_shipped] = 0" if scope.everything else _in("pt.[object_id]", scope.tables)
    tbl_where += _within(scope, "pt.[schema_id]")
    type_where = "ty.[is_user_defined] = 1" if scope.everything else _in("ty.[user_type_id]", scope.types)
    type_where += _within(scope, "ty.[schema_id]")
    tt_where = "tt.[is_user_defined] = 1" if scope.everything else _in("tt.[user_type_id]", scope.types)
    tt_where += _within(scope, "tt.[schema_id]")
    return (
        "/* azsqlcd:read_extended_properties */ "
        "SELECT N'SCHEMA', s.[name], s.[name], CAST(NULL AS nvarchar(20)), CAST(NULL AS nvarchar(128)), "
        "ep.[name], CAST(ep.[value] AS nvarchar(max)) "
        "FROM sys.extended_properties AS ep JOIN sys.schemas AS s ON s.[schema_id] = ep.[major_id] "
        f"WHERE ep.[class] = 3{schema_where} "
        "UNION ALL SELECT CASE RTRIM(o.[type]) WHEN N'U' THEN N'TABLE' WHEN N'SO' THEN N'SEQUENCE' "
        "WHEN N'SN' THEN N'SYNONYM' WHEN N'ET' THEN N'EXTERNAL_TABLE' END, "
        "s.[name], o.[name], CASE WHEN ep.[minor_id] > 0 THEN N'COLUMN' END, c.[name], "
        "ep.[name], CAST(ep.[value] AS nvarchar(max)) "
        "FROM sys.extended_properties AS ep JOIN sys.objects AS o ON o.[object_id] = ep.[major_id] "
        "JOIN sys.schemas AS s ON s.[schema_id] = o.[schema_id] "
        "LEFT JOIN sys.columns AS c ON c.[object_id] = o.[object_id] AND c.[column_id] = ep.[minor_id] "
        f"WHERE ep.[class] = 1 AND o.[type] IN (N'U', N'SO', N'SN', N'ET') AND {obj_where} "
        "UNION ALL SELECT N'TABLE', ps.[name], pt.[name], N'CONSTRAINT', o.[name], "
        "ep.[name], CAST(ep.[value] AS nvarchar(max)) "
        "FROM sys.extended_properties AS ep JOIN sys.objects AS o ON o.[object_id] = ep.[major_id] "
        "JOIN sys.tables AS pt ON pt.[object_id] = o.[parent_object_id] "
        "JOIN sys.schemas AS ps ON ps.[schema_id] = pt.[schema_id] "
        f"WHERE ep.[class] = 1 AND o.[type] IN (N'PK', N'UQ', N'F', N'C', N'D') AND {tbl_where} "
        "UNION ALL SELECT N'TABLE', ps.[name], pt.[name], N'INDEX', i.[name], "
        "ep.[name], CAST(ep.[value] AS nvarchar(max)) "
        "FROM sys.extended_properties AS ep JOIN sys.tables AS pt ON pt.[object_id] = ep.[major_id] "
        "JOIN sys.schemas AS ps ON ps.[schema_id] = pt.[schema_id] "
        "JOIN sys.indexes AS i ON i.[object_id] = ep.[major_id] AND i.[index_id] = ep.[minor_id] "
        f"WHERE ep.[class] = 7 AND {tbl_where} "
        "UNION ALL SELECT N'TYPE', s.[name], ty.[name], CAST(NULL AS nvarchar(20)), "
        "CAST(NULL AS nvarchar(128)), "
        "ep.[name], CAST(ep.[value] AS nvarchar(max)) "
        "FROM sys.extended_properties AS ep JOIN sys.types AS ty ON ty.[user_type_id] = ep.[major_id] "
        "JOIN sys.schemas AS s ON s.[schema_id] = ty.[schema_id] "
        f"WHERE ep.[class] = 6 AND {type_where} "
        "UNION ALL SELECT N'TYPE', s.[name], tt.[name], CASE WHEN ep.[minor_id] > 0 THEN N'COLUMN' END, "
        "c.[name], ep.[name], CAST(ep.[value] AS nvarchar(max)) "
        "FROM sys.extended_properties AS ep "
        "JOIN sys.table_types AS tt ON tt.[type_table_object_id] = ep.[major_id] "
        "JOIN sys.schemas AS s ON s.[schema_id] = tt.[schema_id] "
        "LEFT JOIN sys.columns AS c ON c.[object_id] = tt.[type_table_object_id] "
        "AND c.[column_id] = ep.[minor_id] "
        f"WHERE ep.[class] = 1 AND {tt_where};"
    )


_EXTENDED_QUERIES: dict[str, tuple[Callable[[_Scope], str | None], int]] = {
    "partition_functions": (_partition_functions_sql, 8),
    "partition_schemes": (_partition_schemes_sql, 4),
    "external_data_sources": (_external_data_sources_sql, 7),
    "external_file_formats": (_external_file_formats_sql, 10),
    "external_tables": (_external_tables_sql, 11),
    "external_columns": (_external_columns_sql, 12),
    "change_tracking": (_change_tracking_sql, 2),
    "extended_properties": (_extended_properties_sql, 7),
}


# ------------------------------------------------------------------ values
def _integer(value: object) -> int:
    """A whole number of a decimal column as int. Anything else is a defect of the query, not a fact."""
    if isinstance(value, bool) or not isinstance(value, int | Decimal | str):
        raise TypeError(f"not a whole number: {value!r}")
    try:
        number = int(value)
    except ValueError:
        raise TypeError(f"not a whole number: {value!r}") from None
    if isinstance(value, Decimal) and value != number:
        raise TypeError(f"not a whole number: {value!r}")
    return number


def _expression(text: str | None, what: str) -> Expression:
    """The tokens of catalog expression text. The catalog hides the text from a principal that has
    no VIEW DEFINITION on the object: the tool then knows nothing, and stops."""
    if text is None:
        raise refused(
            "NO_VIEW_DEFINITION",
            f"the definition of {what} cannot be read: this principal has no VIEW DEFINITION on it",
        )
    return Expression.from_sql(text)


def _on(value: object) -> bool:
    """A bit column of an outer join: NULL means the joined row does not exist."""
    return value is not None and flag(value)


def _type_ref(
    schema: str,
    name: str,
    user_defined: object,
    assembly: object,
    max_length: int,
    precision: int,
    scale: int,
) -> TypeRef:
    """The data type in the units of a declaration. sys.columns holds a length in bytes."""
    if flag(user_defined):
        if flag(assembly):
            raise _Reject(f"the CLR type {names.qualified(schema, name)}")
        return TypeRef(name, schema)
    shape = builtin_shape(name)
    if shape in ("length", "length_or_max"):
        if max_length == -1:
            return TypeRef(name, length="max")
        low = name.lower()
        if low == "vector":  # 8 bytes, then 4 bytes for each dimension
            if max_length <= 8 or (max_length - 8) % 4:
                raise _Reject("a vector whose size is not 8 + 4 bytes for each dimension")
            return TypeRef(name, length=(max_length - 8) // 4)
        if low in ("nchar", "nvarchar"):
            if max_length % 2:
                raise _Reject(f"{name} with an odd byte length")
            return TypeRef(name, length=max_length // 2)
        return TypeRef(name, length=max_length)
    if shape == "precision_scale":
        return TypeRef(name, precision=precision, scale=scale)
    if shape == "scale":
        return TypeRef(name, scale=scale)
    return TypeRef(name)  # ValueError for a name that is not a built-in type


def _options(row: tuple[Any, ...], *, ignore_compression: bool = False) -> Options:
    """The options of an index row, as declared: only what is not the default of the engine."""
    fill_factor, padded, ignore_dup, row_locks, page_locks, sequential, no_recompute = row[13:20]
    compression, xml_compression, incremental = row[23], row[24], row[27]
    if not ignore_compression and compression not in (None, *_COMPRESSION):
        raise _Reject("a rowstore index with a compression that is not NONE, ROW or PAGE")
    found = {
        "FILLFACTOR": str(int(fill_factor)) if int(fill_factor) not in (0, 100) else None,
        "PAD_INDEX": "ON" if flag(padded) else None,
        "IGNORE_DUP_KEY": "ON" if flag(ignore_dup) else None,
        "STATISTICS_INCREMENTAL": "ON" if _on(incremental) else None,
        "STATISTICS_NORECOMPUTE": "ON" if _on(no_recompute) else None,
        "ALLOW_ROW_LOCKS": None if flag(row_locks) else "OFF",
        "ALLOW_PAGE_LOCKS": None if flag(page_locks) else "OFF",
        "OPTIMIZE_FOR_SEQUENTIAL_KEY": "ON" if flag(sequential) else None,
        "DATA_COMPRESSION": None if ignore_compression or not compression else _COMPRESSION[compression],
        "XML_COMPRESSION": "ON" if xml_compression else None,
    }
    return tuple(sorted((name, value) for name, value in found.items() if value is not None))


def _columnstore_options(row: tuple[Any, ...], *, ignore_compression: bool = False) -> Options:
    """The options of a columnstore index row, as declared: only what is not the engine default."""
    compression, xml_compression, delay = row[23], row[24], row[25]
    if not ignore_compression and (compression not in (None, *_COLUMNSTORE_COMPRESSION) or xml_compression):
        raise _Reject("a columnstore index with a compression that is not COLUMNSTORE or COLUMNSTORE_ARCHIVE")
    found = {
        "COMPRESSION_DELAY": str(int(delay)) if delay else None,
        "DATA_COMPRESSION": None
        if ignore_compression
        else ("COLUMNSTORE_ARCHIVE" if compression == 4 else None),
    }
    return tuple(sorted((name, value) for name, value in found.items() if value is not None))


# ------------------------------------------------------------------ one table or table type
@dataclass
class _Parts:
    """What one table or table type gives beside its columns: capture, names, renames."""

    key: str
    table: str
    is_type: bool  # a table type: its constraints have no name in the model
    taken: set[str]  # case-folded constraint and index names of the table that a human gave
    capture: dict[str, Any]
    versioned: bool = False  # system-versioned: only such a table has period columns
    system_named: list[SystemNamed] = field(default_factory=list)

    def name(self, kind: str, live: str, system: bool, fixed: str) -> str:
        """The name of a constraint in the capture (and in the model of a table)."""
        if not system:
            return live
        if len(fixed) > IDENTIFIER_MAX:
            raise _Reject(f"the fixed name of a {kind} constraint is longer than {IDENTIFIER_MAX} characters")
        self.taken.add(fold(fixed))
        if not self.is_type:
            self.system_named.append(SystemNamed(self.key, kind, live, fixed))
        return fixed

    def numbered(self, prefix: str) -> str:
        """prefix_<n> with the lowest n that no constraint of the table has."""
        return next(name for n in itertools.count(1) if fold(name := f"{prefix}_{n}") not in self.taken)

    def put(self, label: str, value: dict[str, Any]) -> None:
        if label in self.capture:
            raise _Reject(f"two of its sub-objects come to the name {label}")
        self.capture[label] = value

    def model_name(self, name: str) -> str | None:
        return None if self.is_type else name


def _refused_properties(row: tuple[Any, ...]) -> list[str]:
    """What a column row holds that the model cannot."""
    column_set, encryption, filestream, xml_collection = row[20], row[22], row[24], row[27]
    found = (
        ("a column set", flag(column_set)),
        ("Always Encrypted", encryption is not None),
        ("FILESTREAM", flag(filestream)),
        ("typed xml", bool(xml_collection)),
    )
    return [text for text, present in found if present]


def _generated(parts: _Parts, row: tuple[Any, ...]) -> tuple[str | None, bool]:
    """(generated, hidden) of a column row: the period columns of a system-versioned table."""
    name, code, hidden = row[2], int(row[25] or 0), flag(row[26])
    if code not in _GENERATED:
        raise _Reject(f"column {names.quote(name)}: GENERATED ALWAYS of a kind that is not a period (ledger)")
    generated = _GENERATED[code]
    if generated is None:
        if hidden:
            raise _Reject(f"column {names.quote(name)}: HIDDEN on a column that is not a period column")
        return None, False
    if not parts.versioned:
        raise _Reject(
            f"column {names.quote(name)}: GENERATED ALWAYS AS {generated.replace('_', ' ')} on a table "
            "that is not system-versioned"
        )
    return generated, hidden


def _masked(parts: _Parts, row: tuple[Any, ...]) -> str | None:
    """The masking function of a column row, as sys.masked_columns holds it; None without a mask."""
    name, masked, function = row[2], flag(row[21]), row[28]
    if not masked and function is None:
        return None
    shown = f"column {names.quote(name)}: dynamic data masking"
    if parts.is_type:
        raise _Reject(f"{shown} in a table type")
    if flag(row[16]):
        raise _Reject(f"{shown} on a computed column")
    if not masked or not isinstance(function, str) or not function.strip():
        raise _Reject(f"{shown} whose masking function cannot be read")
    return function


def _columns(parts: _Parts, column_rows: Rows, default_rows: Rows) -> tuple[Column, ...]:
    defaults = {row[1]: row for row in default_rows}
    columns: list[Column] = []
    for row in sorted(column_rows, key=lambda r: r[1]):
        column_id, name, type_schema, type_name, user_defined, assembly = row[1:7]
        max_length, precision, scale, is_nullable, collation, is_identity, seed, increment = row[7:15]
        identity_nfr, is_computed, definition, is_persisted, is_sparse = row[15:20]
        is_rowguidcol = row[23]
        refused = _refused_properties(row)
        if refused:
            raise _Reject(f"column {names.quote(name)}: {', '.join(refused)}")
        generated, hidden = _generated(parts, row)
        masked = _masked(parts, row)
        computed, nullable = flag(is_computed), flag(is_nullable)
        persisted = computed and flag(is_persisted)
        identity = (
            Identity(_integer(seed), _integer(increment), _on(identity_nfr)) if flag(is_identity) else None
        )
        # A fact that an older capture did not hold is written only when it is set: the capture
        # of a column that does not use it stays what it was, so no stored capture drifts.
        used = {
            "identity_not_for_replication": identity is not None and identity.not_for_replication,
            "is_rowguidcol": flag(is_rowguidcol),
            "is_sparse": flag(is_sparse),
        }
        # written only for a period column, so that the capture of every other column stays as it was
        period: dict[str, Any] = {} if generated is None else {"generated_always": generated}
        parts.put(
            f"column {names.quote(name)}",
            {
                "type": type_name,
                "type_schema": type_schema if flag(user_defined) else None,
                "max_length": int(max_length),
                "precision": int(precision),
                "scale": int(scale),
                "is_nullable": nullable,
                "identity": None if identity is None else [identity.seed, identity.increment],
                "is_computed": computed,
                "is_persisted": persisted,
                "definition": definition if computed else None,
                "collation": collation,
                **period,
                **({"is_hidden": True} if hidden else {}),
                # written only for a masked column: the capture of every other column stays as it was
                **({} if masked is None else {"masking_function": masked}),
                **{key: True for key, value in used.items() if value},
            },
        )
        if computed:
            expression = _expression(definition, f"column {names.quote(name)} of {parts.key}")
            columns.append(
                Column(
                    name,
                    None,
                    False if persisted and not nullable else None,
                    computed=Computed(expression, persisted),
                )
            )
            continue
        default: DefaultConstraint | None = None
        if column_id in defaults:
            live, text, system = defaults[column_id][2:5]
            final = parts.name("DEFAULT", live, parts.is_type or flag(system), f"DF_{parts.table}_{name}")
            parts.put(
                f"constraint {names.quote(final)}", {"kind": "DEFAULT", "column": name, "expression": text}
            )
            expression = _expression(text, f"the DEFAULT of column {names.quote(name)} of {parts.key}")
            default = DefaultConstraint(parts.model_name(final), expression)
        type_ = _type_ref(type_schema, type_name, user_defined, assembly, max_length, precision, scale)
        columns.append(
            Column(
                name,
                type_,
                nullable,
                identity,
                default,
                None,
                collation,
                generated=generated,
                hidden=hidden,
                masked=masked,
                rowguidcol=flag(is_rowguidcol),
                sparse=flag(is_sparse),
            )
        )
    parts.capture["columns"] = sorted((c.name for c in columns), key=fold)
    return tuple(columns)


def _partition(row: tuple[Any, ...], members: Rows, *, has_per_partition: bool = False) -> Partition | None:
    """The partition scheme and the partitioning column of a heap or index row; None on a filegroup.

    Refuses per-partition compression only when no per-partition compression rows were read for the
    object (legacy contract). The model never reads a partitioned object as one that is not: when
    one catalog fact says "partitioned" and the scheme or the column is not there (a principal that
    cannot see the scheme), the table stays outside the model.
    """
    name, data_space, partition_count, scheme, kinds = row[2], row[21], row[22], row[26], row[28]
    what = "the heap" if name is None else f"index {names.quote(name)}"
    if int(kinds or 0) > 1 and not has_per_partition:
        raise _Reject(
            f"{what}: its partitions do not all have the same compression; "
            "per-partition compression is outside the model"
        )
    columns = [r[6] for r in members if int(r[8] or 0) > 0]
    # sys.data_spaces.type is char(2); a driver can give a char value with padding
    on_scheme = data_space is not None and str(data_space).strip() == "PS"
    if not (on_scheme or scheme is not None or columns or int(partition_count) > 1):
        return None
    if not on_scheme or scheme is None or len(columns) != 1:
        raise _Reject(
            f"{what}: it is partitioned, and the catalog does not give its partition scheme or its "
            "partitioning column"
        )
    return Partition(scheme, columns[0])


def _decode_partition_compressions(
    raw_rows: Rows, *, columnstore: bool, what: str
) -> tuple[tuple[int, str], ...]:
    table = _COLUMNSTORE_COMPRESSION if columnstore else _COMPRESSION
    out: list[tuple[int, str]] = []
    for _, _, part_num, comp in sorted(raw_rows, key=lambda r: int(r[2])):
        code = int(comp or 0)
        if code not in table:
            raise _Reject(f"{what}: partition {part_num} has an unsupported compression code {code}")
        out.append((int(part_num), table[code]))
    return tuple(out)


def _keys_and_indexes(
    parts: _Parts,
    index_rows: Rows,
    index_column_rows: Rows,
    part_comp_rows: dict[int, Rows] | None = None,
) -> tuple[list[Constraint], list[Index], str | None, Partition | None, tuple[tuple[int, str], ...]]:
    """(keys, indexes, DATA_COMPRESSION of the heap: ROW, PAGE or None, the place of the table,
    per-partition compressions of the heap)."""
    heap: str | None = None
    heap_part_comp: tuple[tuple[int, str], ...] = ()
    columns_of: dict[Any, Rows] = defaultdict(list)
    for row in index_column_rows:
        columns_of[row[1]].append(row)
    # never part of the table: a tuning tool made it, not a release
    real = [row for row in index_rows if int(row[3]) == 0 or not (flag(row[9]) or flag(row[10]))]
    pc_map = part_comp_rows or {}
    schemes = {
        row[1]: _partition(row, columns_of[row[1]], has_per_partition=bool(pc_map.get(int(row[1]))))
        for row in real
    }
    # the heap (index_id 0) or the clustered index (index_id 1) is the table
    table_on = next((schemes[index_id] for index_id in (0, 1) if index_id in schemes), None)
    constraints: list[Constraint] = []
    indexes: list[Index] = []
    for row in sorted(real, key=lambda r: r[1]):
        index_id, name, type_code, type_desc, unique, primary, unique_constraint, system = row[1:9]
        has_filter, filter_text = row[11:13]
        disabled, compression, xml_compression = row[20], row[23], row[24]
        kinds = int(row[28] or 0)
        kind = int(type_code)
        per_part_raw = pc_map.get(int(index_id), []) if kinds > 1 else []
        # the canonical state of a key or an index on a filegroup: ON [PRIMARY] is a state of its
        # own only on a partitioned table
        on: Place | None = schemes[index_id] or (ON_PRIMARY if table_on is not None else None)
        place: dict[str, Any] = (
            {"partition": {"scheme": on.scheme, "column": on.column}} if isinstance(on, Partition) else {}
        )
        if kind == 0:
            if xml_compression:
                raise _Reject("a heap with XML compression")
            if per_part_raw:
                heap_part_comp = _decode_partition_compressions(
                    per_part_raw, columnstore=False, what="the heap"
                )
                heap = None
            else:
                if compression not in (None, *_COMPRESSION):
                    raise _Reject("a heap with a compression that is not NONE, ROW or PAGE")
                heap = _COMPRESSION[compression] if compression else None
            continue
        members = columns_of[index_id]
        if kind in _COLUMNSTORE:
            if flag(primary) or flag(unique_constraint):
                raise _Reject("a key constraint on a columnstore index")
            ordered = sorted((r for r in members if r[7]), key=lambda r: r[7])
            order = tuple(KeyColumn(r[6]) for r in ordered)
            # A clustered columnstore index holds every column of the table: it has no list. The
            # partitioning column that the engine added to a nonclustered one is not in its list.
            stated = [r for r in members if flag(r[5]) or not int(r[8] or 0)]
            listed = () if kind == 5 else tuple(r[6] for r in sorted(stated, key=lambda r: r[3]))
            pcs = (
                _decode_partition_compressions(
                    per_part_raw, columnstore=True, what=f"index {names.quote(name)}"
                )
                if per_part_raw
                else ()
            )
            options = _columnstore_options(row, ignore_compression=bool(pcs))
            filtered = flag(has_filter)
            pc_cap: dict[str, Any] = {"partition_compressions": [[p, c] for p, c in pcs]} if pcs else {}
            parts.put(
                f"index {names.quote(name)}",
                {
                    "columnstore": True,
                    "unique": False,
                    "clustered": kind == 5,
                    "columns": [[c.name, False] for c in order],
                    "options": dict(options),
                    "is_disabled": flag(disabled),
                    "included": sorted(listed, key=fold),
                    "filter": filter_text if filtered else None,
                    **place,
                    **pc_cap,
                },
            )
            what = f"index {names.quote(name)} of {parts.key}"
            where = _expression(filter_text, what) if filtered else None
            indexes.append(
                Index(
                    name,
                    False,
                    kind == 5,
                    order,
                    listed,
                    where,
                    options,
                    True,
                    on=on,
                    partition_compressions=pcs,
                )
            )
            continue
        if kind not in _ROWSTORE:
            raise _Reject(f"an index of the type {type_desc}")
        keys = [r for r in sorted(members, key=lambda r: r[2]) if int(r[2]) > 0]
        key_columns = tuple(KeyColumn(r[6], flag(r[4])) for r in keys)
        included = tuple(r[6] for r in sorted(members, key=lambda r: r[3]) if flag(r[5]))
        pcs = (
            _decode_partition_compressions(per_part_raw, columnstore=False, what=f"index {names.quote(name)}")
            if per_part_raw
            else ()
        )
        options = _options(row, ignore_compression=bool(pcs))
        pc_cap = {"partition_compressions": [[p, c] for p, c in pcs]} if pcs else {}
        shape = {
            "clustered": kind == 1,
            "columns": [[c.name, c.descending] for c in key_columns],
            "options": dict(options),
            "is_disabled": flag(disabled),
            **place,  # written only on a partition scheme: every other capture stays as it was
            **pc_cap,
        }
        if flag(primary) or flag(unique_constraint):
            what = "PRIMARY KEY" if flag(primary) else "UNIQUE"
            fixed = (
                f"PK_{parts.table}" if flag(primary) else "_".join(["UQ", parts.table, *(r[6] for r in keys)])
            )
            final = parts.name(what, name, parts.is_type or flag(system), fixed)
            parts.put(f"constraint {names.quote(final)}", {"kind": what, **shape})
            cls = PrimaryKey if flag(primary) else Unique
            constraints.append(cls(parts.model_name(final), kind == 1, key_columns, options, on, pcs))
            continue
        filtered = flag(has_filter)
        parts.put(
            f"index {names.quote(name)}",
            {
                "unique": flag(unique),
                **shape,
                "included": sorted(included, key=fold),
                "filter": filter_text if filtered else None,
            },
        )
        where = _expression(filter_text, f"index {names.quote(name)} of {parts.key}") if filtered else None
        indexes.append(
            Index(
                name,
                flag(unique),
                kind == 1,
                key_columns,
                included,
                where,
                options,
                on=on,
                partition_compressions=pcs,
            )
        )
    return constraints, indexes, heap, table_on, heap_part_comp


def _checks(parts: _Parts, check_rows: Rows) -> list[Constraint]:
    found: list[Constraint] = []
    # the engine names have no meaning, so the number of a fixed name follows the definition
    for row in sorted(check_rows, key=lambda r: (parts.is_type or flag(r[3]), r[2])):
        name, definition, system, disabled, not_trusted, not_for_replication = row[1:7]
        system = parts.is_type or flag(system)
        final = parts.name("CHECK", name, system, parts.numbered(f"CK_{parts.table}") if system else "")
        parts.put(
            f"constraint {names.quote(final)}",
            {
                "kind": "CHECK",
                "expression": definition,
                "is_disabled": flag(disabled),
                "is_not_trusted": flag(not_trusted),
                "is_not_for_replication": flag(not_for_replication),
            },
        )
        expression = _expression(definition, f"a CHECK constraint of {parts.key}")
        found.append(Check(parts.model_name(final), expression, flag(not_for_replication)))
    return found


def _foreign_keys(parts: _Parts, rows_: Rows) -> list[Constraint]:
    grouped: dict[str, Rows] = defaultdict(list)
    for row in rows_:
        grouped[row[1]].append(row)
    keys: list[tuple[bool, str, tuple[str, ...], tuple[str, ...], tuple[Any, ...]]] = []
    for group in grouped.values():
        group.sort(key=lambda r: r[10])
        first = group[0]
        keys.append(
            (flag(first[2]), fold(first[4]), tuple(r[11] for r in group), tuple(r[12] for r in group), first)
        )
    found: list[Constraint] = []
    for system, _, columns, ref_columns, first in sorted(keys, key=lambda k: k[:4]):
        name, ref_schema, ref_table, on_delete, on_update = first[1], first[3], first[4], first[5], first[6]
        disabled, not_trusted, not_for_replication = first[7:10]
        fixed = parts.numbered(f"FK_{parts.table}_{ref_table}") if system else ""
        final = parts.name("FOREIGN KEY", name, system, fixed)
        key = ForeignKey(
            final,
            columns,
            ref_schema,
            ref_table,
            ref_columns,
            on_delete.replace("_", " "),
            on_update.replace("_", " "),
            flag(not_for_replication),
        )
        parts.put(
            f"constraint {names.quote(final)}",
            {
                "kind": "FOREIGN KEY",
                "columns": list(columns),
                "ref_schema": ref_schema,
                "ref_table": ref_table,
                "ref_columns": list(ref_columns),
                "on_delete": key.on_delete,
                "on_update": key.on_update,
                "is_disabled": flag(disabled),
                "is_not_trusted": flag(not_trusted),
                "is_not_for_replication": flag(not_for_replication),
            },
        )
        found.append(key)
    return found


def _retention(period: object, unit: object) -> tuple[int, str] | None:
    """HISTORY_RETENTION_PERIOD of a system-versioned table; None is INFINITE."""
    if unit is None or _integer(unit) == -1:
        return None
    name = _RETENTION_UNITS.get(_integer(unit))
    if name is None or period is None:
        raise _Reject("a history retention period in a unit that is not DAY, WEEK, MONTH or YEAR")
    return _integer(period), name


def _tabular(
    head: tuple[Any, ...],
    child: dict[str, Rows],
    part_comp_rows: dict[int, Rows] | None = None,
    change_tracking: ChangeTracking | None = None,
) -> _Built:
    """The model object and the capture of one table or table type. ValueError: outside the model."""
    kind, schema, name, temporal_type, ledger, memory, node, edge, external, fulltext = head[1:11]
    history_schema, history_table, retention_period, retention_unit, period_start, period_end = head[11:17]
    is_type = kind == "TYPE"
    temporal_type = int(temporal_type or 0)
    versioned = temporal_type == _VERSIONED
    period = any(value is not None for value in (period_start, period_end))
    outside = (
        # read_model takes a history table out before this point: it is owned by its current table
        ("a history table of a temporal table", temporal_type == _HISTORY),
        (
            "a temporal table of a kind that the tool does not know",
            temporal_type not in (0, _HISTORY, _VERSIONED),
        ),
        (
            "a period (PERIOD FOR SYSTEM_TIME) on a table that is not system-versioned",
            period and not versioned,
        ),
        (
            "a system-versioned temporal table whose period or history table cannot be read",
            versioned and None in (history_schema, history_table, period_start, period_end),
        ),
        ("a ledger table", bool(ledger)),
        ("memory-optimized", flag(memory)),
        ("a graph table", flag(node) or flag(edge)),
        ("an external table", flag(external)),
        ("a full-text index", flag(fulltext)),
    )
    reasons = [text for text, present in outside if present]
    if reasons:
        raise _Reject(", ".join(reasons))
    human = [row[2] for row in child["defaults"] if not flag(row[4])]
    human += [row[1] for row in child["checks"] if not flag(row[3])]
    human += [row[1] for row in child["foreign_keys"] if not flag(row[2])]
    human += [row[2] for row in child["indexes"] if row[2] is not None and not _on(row[8])]
    parts = _Parts(
        names.object_key(kind, schema, name),
        name,
        is_type,
        set() if is_type else {fold(n) for n in human},
        {"kind": kind, "class": "table"} if is_type else {"kind": kind},
        versioned,
    )
    columns = _columns(parts, child["columns"], child["defaults"])
    constraints, indexes, heap, table_on, heap_part_comp = _keys_and_indexes(
        parts, child["indexes"], child["index_columns"], part_comp_rows
    )
    if is_type and table_on is not None:
        raise _Reject("a table type on a partition scheme")
    if not is_type:
        # properties of their own, always there: a capture that an older tool stored does not hold
        # them, and what a stored capture does not hold takes no part in a comparison
        parts.capture["heap_compression"] = heap
        parts.capture["partition"] = (
            None if table_on is None else {"scheme": table_on.scheme, "column": table_on.column}
        )
        if heap_part_comp:
            parts.capture["partition_compressions"] = [[p, c] for p, c in heap_part_comp]
    constraints += _checks(parts, child["checks"])
    constraints += _foreign_keys(parts, child["foreign_keys"])
    if is_type:
        return TableType(schema, name, columns, tuple(constraints), tuple(indexes)), parts.capture, []
    temporal: Temporal | None = None
    if versioned:
        retention = _retention(retention_period, retention_unit)
        temporal = Temporal(period_start, period_end, history_schema, history_table, retention)
        parts.capture["temporal"] = {
            "period_start": period_start,
            "period_end": period_end,
            "history_schema": history_schema,
            "history_table": history_table,
            "retention": None if retention is None else list(retention),
        }
    if change_tracking is not None:
        parts.capture["change_tracking"] = {"track_columns_updated": change_tracking.track_columns_updated}
    table = Table(
        schema,
        name,
        columns,
        tuple(constraints),
        tuple(indexes),
        temporal,
        heap,
        table_on,
        heap_part_comp,
        change_tracking=change_tracking,
    )
    return table, parts.capture, parts.system_named


# ------------------------------------------------------------------ the other kinds
def _alias_type(row: tuple[Any, ...]) -> _Built:
    schema, name, base, assembly, max_length, precision, scale, is_nullable = row
    if flag(assembly) or base is None:
        raise _Reject("a CLR type")
    obj = AliasType(
        schema, name, _type_ref("sys", base, 0, 0, max_length, precision, scale), flag(is_nullable)
    )
    capture = {
        "kind": "TYPE",
        "class": "alias",
        "base_type": base,
        "max_length": int(max_length),
        "precision": int(precision),
        "scale": int(scale),
        "is_nullable": obj.nullable,
    }
    return obj, capture, []


# Capture properties that a drift comparison leaves out, by the kind of the object.
# start_value of a sequence (RO-3): on a real Azure SQL Database sys.sequences.start_value equals
# current_value on every sequence, and the database reseeds with ALTER SEQUENCE ... RESTART WITH.
# If RESTART WITH moves start_value, the value changes whenever the application reseeds, and a
# drift report of it is noise that hides real drift. Not proven by a write yet: the live spike
# decides (CREATE SEQUENCE, ALTER SEQUENCE ... RESTART WITH n, read start_value). Until then the
# capture and the model keep the value, so read-back and the baseline report still compare START
# WITH with the file; only drift (tables.Hooks.table_drift) leaves it out.
NOT_IN_DRIFT: dict[str, frozenset[str]] = {"SEQUENCE": frozenset({"start_value"})}


def with_stored_defaults(capture: dict[str, Any]) -> dict[str, Any]:
    """A stored capture of a table, with the value that an older tool left out but could know.

    No earlier tool held a partitioned table (its reader refused each one), so a table capture
    without 'partition' was taken of a table that was not partitioned. Without this, a heap moved
    onto a scheme behind the tool is no drift: its keys and indexes stay on [PRIMARY] and their
    captures do not change.
    """
    if capture.get("kind") == "TABLE" and "partition" not in capture:
        return {**capture, "partition": None}
    return capture


def _sequence(row: tuple[Any, ...]) -> _Built:
    schema, name, type_schema, type_name, user_defined, precision, scale = row[:7]
    start, increment, minimum, maximum = (_integer(value) for value in row[7:11])
    cycling, cached, cache_size = flag(row[11]), flag(row[12]), row[13]
    size = _integer(cache_size) if cached and cache_size is not None else None
    type_ = _type_ref(type_schema, type_name, user_defined, 0, 0, precision, scale)
    obj = Sequence(schema, name, type_, start, increment, minimum, maximum, cycling, cached, size)
    capture = {
        "kind": "SEQUENCE",
        "type": type_name,
        "type_schema": type_schema if flag(user_defined) else None,
        "precision": int(precision),
        "scale": int(scale),
        "start_value": start,
        "increment": increment,
        "minimum_value": minimum,
        "maximum_value": maximum,
        "is_cycling": cycling,
        "is_cached": cached,
        "cache_size": size,
    }
    return obj, capture, []


def _synonym(row: tuple[Any, ...]) -> _Built:
    schema, name, base = row
    tokens = significant(tokenize(base))
    parts = [t.value for t in tokens[::2] if t.kind in ("word", "bident", "qident")]
    dots = [t for t in tokens[1::2] if t.kind == "op" and t.text == "."]
    if len(parts) + len(dots) != len(tokens) or len(parts) != len(dots) + 1:
        raise _Reject("a base object name that is not a name")
    if len(parts) != 2:
        raise _Reject(f"a base object name with {len(parts)} part(s); the model holds [schema].[name]")
    return Synonym(schema, name, parts[0], parts[1]), {"kind": "SYNONYM", "base_object_name": base}, []


_NUMERIC_BOUNDARY_TYPES = frozenset(
    {
        "tinyint",
        "smallint",
        "int",
        "bigint",
        "decimal",
        "numeric",
        "smallmoney",
        "money",
        "float",
        "real",
        "bit",
    }
)


def _boundary_expression(input_type: TypeRef, raw: object) -> Expression:
    text = str(raw)
    low = input_type.name.lower()
    if low in _NUMERIC_BOUNDARY_TYPES:
        return Expression.from_sql(text)
    if low in ("nchar", "nvarchar"):
        return Expression.from_sql(names.sql_literal(text))
    escaped = text.replace("'", "''")
    return Expression.from_sql(f"'{escaped}'")


def _partition_function(group: Rows) -> _Built:
    first = group[0]
    name, type_name, max_length, precision, scale, right = first[:6]
    input_type = _type_ref("sys", type_name, 0, 0, int(max_length), int(precision), int(scale))
    side = "RIGHT" if flag(right) else "LEFT"
    ordered = sorted((r for r in group if r[6] is not None), key=lambda r: int(r[6]))
    boundaries = tuple(_boundary_expression(input_type, r[7]) for r in ordered)
    obj = PartitionFunction(name, input_type, side, boundaries)
    capture = {
        "kind": "PARTITION_FUNCTION",
        "type": type_name,
        "max_length": int(max_length),
        "precision": int(precision),
        "scale": int(scale),
        "range_side": side,
        "boundaries": [str(r[7]) for r in ordered],
    }
    return obj, capture, []


def _partition_scheme(group: Rows) -> _Built:
    ordered = sorted(group, key=lambda r: int(r[2]))
    name, fn_name = ordered[0][0], ordered[0][1]
    fgs = tuple(str(r[3]) for r in ordered)
    if len({fold(fg) for fg in fgs}) == 1:
        obj = PartitionScheme(name, fn_name, all_to=fgs[0])
        capture_fgs = [fgs[0]]
    else:
        obj = PartitionScheme(name, fn_name, filegroups=fgs)
        capture_fgs = list(fgs)
    capture = {
        "kind": "PARTITION_SCHEME",
        "function": fn_name,
        "filegroups": capture_fgs,
    }
    return obj, capture, []


def _external_data_source(row: tuple[Any, ...]) -> _Built:
    name, type_desc, location, db_name, cred, shard_map, pushdown = row
    if not location:
        raise _Reject("an external data source with no LOCATION")
    source_type = str(type_desc).strip().upper() if type_desc else None
    pd = str(pushdown).strip().upper() if pushdown else None
    if pd not in (None, "ON", "OFF"):
        pd = None
    obj = ExternalDataSource(
        name=name,
        location=str(location),
        source_type=source_type or None,
        database_name=str(db_name) if db_name else None,
        credential=str(cred) if cred else None,
        shard_map_name=str(shard_map) if shard_map else None,
        pushdown=pd,
    )
    capture = {
        "kind": "EXTERNAL_DATA_SOURCE",
        "source_type": obj.source_type,
        "location": obj.location,
        "database_name": obj.database_name,
        "credential": obj.credential,
        "shard_map_name": obj.shard_map_name,
        "pushdown": obj.pushdown,
    }
    return obj, capture, []


def _external_file_format(row: tuple[Any, ...]) -> _Built:
    (
        name,
        format_type,
        field_term,
        str_delim,
        date_fmt,
        use_type_default,
        serde,
        row_term,
        encoding,
        compression,
    ) = row
    fmt = str(format_type).strip().upper()
    opts: dict[str, str] = {}
    if field_term is not None:
        opts["FORMAT_OPTIONS.FIELD_TERMINATOR"] = f"str:{field_term}"
    if str_delim is not None:
        opts["FORMAT_OPTIONS.STRING_DELIMITER"] = f"str:{str_delim}"
    if date_fmt is not None:
        opts["FORMAT_OPTIONS.DATE_FORMAT"] = f"str:{date_fmt}"
    if use_type_default is not None:
        opts["FORMAT_OPTIONS.USE_TYPE_DEFAULT"] = f"kw:{'TRUE' if flag(use_type_default) else 'FALSE'}"
    if row_term is not None:
        opts["FORMAT_OPTIONS.ROW_TERMINATOR"] = f"str:{row_term}"
    if encoding is not None:
        opts["FORMAT_OPTIONS.ENCODING"] = f"str:{encoding}"
    if serde is not None:
        opts["SERDE_METHOD"] = f"str:{serde}"
    if compression is not None:
        opts["DATA_COMPRESSION"] = f"str:{compression}"
    options = tuple(sorted(opts.items()))
    obj = ExternalFileFormat(name=name, format_type=fmt, options=options)
    capture = {
        "kind": "EXTERNAL_FILE_FORMAT",
        "format_type": fmt,
        "options": dict(options),
    }
    return obj, capture, []


def _external_table(head: tuple[Any, ...], col_rows: Rows) -> _Built:
    (
        _,
        schema,
        name,
        data_source,
        remote_schema,
        remote_object,
        location,
        file_format,
        reject_type,
        reject_value,
        reject_sample,
    ) = head
    columns: list[Column] = []
    capture: dict[str, Any] = {
        "kind": "EXTERNAL_TABLE",
        "data_source": str(data_source),
        "schema_name": str(remote_schema) if remote_schema is not None else None,
        "object_name": str(remote_object) if remote_object is not None else None,
        "location": str(location) if location is not None else None,
        "file_format": str(file_format) if file_format is not None else None,
    }
    for row in sorted(col_rows, key=lambda r: int(r[1])):
        _, _, cname, tschema, tname, udt, asm, max_len, prec, scale, nullable, collation = row
        type_ = _type_ref(tschema, tname, udt, asm, int(max_len), int(prec), int(scale))
        columns.append(Column(cname, type_, flag(nullable), collation=collation))
        capture[f"column {names.quote(cname)}"] = {
            "type": tname,
            "type_schema": tschema if flag(udt) else None,
            "max_length": int(max_len),
            "precision": int(prec),
            "scale": int(scale),
            "is_nullable": flag(nullable),
            "collation": collation,
        }
    capture["columns"] = sorted((c.name for c in columns), key=fold)
    reject_opts: dict[str, str] = {}
    if reject_type is not None:
        reject_opts["REJECT_TYPE"] = str(reject_type).strip().upper()
    if reject_value is not None:
        reject_opts["REJECT_VALUE"] = str(reject_value)
    if reject_sample is not None:
        reject_opts["REJECT_SAMPLE_VALUE"] = str(reject_sample)
    if reject_opts:
        capture["reject_options"] = dict(sorted(reject_opts.items()))
    obj = ExternalTable(
        schema=schema,
        name=name,
        columns=tuple(columns),
        data_source=str(data_source),
        schema_name=str(remote_schema) if remote_schema is not None else None,
        object_name=str(remote_object) if remote_object is not None else None,
        location=str(location) if location is not None else None,
        file_format=str(file_format) if file_format is not None else None,
        reject_options=tuple(sorted(reject_opts.items())),
    )
    return obj, capture, []


# ------------------------------------------------------------------ read_model
def _clashes(
    objects: Iterable[ModelObject], system_named: Iterable[SystemNamed], taken: Collection[tuple[str, str]]
) -> dict[str, str]:
    """Case-folded table key -> a fixed name of the table that something else in its schema has too.

    Constraints, tables, sequences, synonyms and modules of one schema are one namespace. taken:
    case-folded (schema, name) of what the schema holds outside the model. A fixed name is never
    the live name of its own constraint, so a name of taken is always the name of another object.
    """
    owners: Counter[tuple[str, str]] = Counter()
    for obj in objects:
        if isinstance(obj, DatabaseObject | AliasType | TableType):
            continue
        owners[fold(obj.schema), fold(obj.name)] += 1
        if isinstance(obj, Table):
            used = [c.name for c in obj.constraints] + [c.default.name for c in obj.columns if c.default]
            owners.update((fold(obj.schema), fold(name)) for name in used if name)
    found: dict[str, str] = {}
    for item in system_named:
        schema = names.parse_object_key(item.table_key)[1] or ""
        name = fold(schema), fold(item.fixed_name)
        if owners[name] > 1 or name in taken:
            found[fold(item.table_key)] = item.fixed_name
    return found


def database_collation(session: Session) -> str | None:
    """The collation of the database; None when the engine gives no answer.

    Tag azsqlcd:database_collation. The column reader gives no collation for a column that has
    this one, so a comparison with a file that states it needs the name.
    """
    found = rows(
        session,
        "/* azsqlcd:database_collation */ "
        "SELECT CAST(DATABASEPROPERTYEX(DB_NAME(), N'Collation') AS nvarchar(128));",
    )
    return str(found[0][0]) if len(found) == 1 and found[0][0] is not None else None


def history_tables(session: Session) -> dict[str, str]:
    """Key of each history table of the database -> key of its system-versioned table. Read-only.

    Tag azsqlcd:history_tables. Rows: (history_schema, history_table, schema_name, name).

    A history table is a row of sys.objects, but it is no object that a release manages: the
    engine owns it. A list of live objects without a managed row leaves these keys out.
    """
    found = rows(
        session,
        "/* azsqlcd:history_tables */ SELECT hs.[name], h.[name], s.[name], t.[name] "
        "FROM sys.tables AS t JOIN sys.schemas AS s ON s.[schema_id] = t.[schema_id] "
        "JOIN sys.tables AS h ON h.[object_id] = t.[history_table_id] "
        "JOIN sys.schemas AS hs ON hs.[schema_id] = h.[schema_id] "
        f"WHERE t.[temporal_type] = {_VERSIONED};",
    )
    return {
        names.object_key("TABLE", history_schema, history): names.object_key("TABLE", schema, name)
        for history_schema, history, schema, name in found
    }


def read_model(
    session: Session,
    keys: Collection[str] | None = None,
    *,
    taken: Collection[tuple[str, str]] = (),
    scope: Scope | None = None,
    include_extended: bool = False,
) -> CatalogRead:
    """The table-class objects of the catalog as a model, with their captures.

    keys None: every schema, table, type, sequence and synonym that Microsoft did not ship,
    outside schema azsqlcd (and when include_extended is True: partition functions, partition
    schemes, external data sources, external file formats and external tables). A schema is in the
    model when it holds an object of the model or a module, and is not a built-in schema. keys
    given: the objects of these keys that exist; an asked schema is in the model when it exists and
    is not built in. The objects come back under the key that the catalog names give; match an asked
    key with model.fold.

    A history table of a system-versioned table is in `history_tables` with the key of its current
    table and nowhere else: the engine owns it. The schema of the history table of a table of the
    model is in the model, as the schema of the table is.

    An object with a property that the model cannot hold is in `unsupported` with the code
    UNSUPPORTED and a reason; it is not in the model and has no capture. So is a table with an
    engine-named constraint whose fixed name is not free in its schema: another object of the
    model has it, an object that was read and is outside the model has it, or it is in `taken`,
    the (schema, name) pairs that the caller knows as taken (export gives every row of sys.objects).

    scope, with keys None: the [scope] of the read. Only its schemas are read; an object that it
    does not manage (config.out_of_scope) is in no list of the result, and still holds its name in
    its schema. An external table of its schemas is skipped by its type when not read via
    read_external_tables: in `external_tables`, with no column read. A history table is listed only
    for a current table in the scope.
    """
    found: dict[str, Rows] = defaultdict(list)
    for part in _scopes(keys, scope if keys is None else None, include_extended=include_extended):
        for name, (build, width) in (*_QUERIES.items(), *_EXTENDED_QUERIES.items()):
            batch = build(part)
            fetched = [] if batch is None else rows(session, batch)
            if any(len(row) != width for row in fetched):
                # a row of another shape would be read as an object outside the model; it is a defect
                raise RuntimeError(f"the catalog query {name} gave a row that has not {width} columns")
            found[name] += fetched

    mixed_oids = sorted({int(r[0]) for r in found["indexes"] if int(r[28] or 0) > 1})
    part_comp_by_obj: dict[Any, dict[int, Rows]] = defaultdict(lambda: defaultdict(list))
    if mixed_oids:
        for chunk in itertools.batched(mixed_oids, KEY_CHUNK):
            pc_rows = rows(session, _partition_compressions_sql(chunk))
            if any(len(row) != 4 for row in pc_rows):
                raise RuntimeError(
                    "the catalog query partition_compressions gave a row that has not 4 columns"
                )
            for row in pc_rows:
                part_comp_by_obj[row[0]][int(row[1])].append(row)

    objects: dict[str, ModelObject] = {}
    captures: dict[str, dict[str, Any]] = {}
    system_named: list[SystemNamed] = []
    unsupported: list[Unsupported] = []

    outside = {(fold(schema), fold(name)) for schema, name in taken}  # names that are not free
    managed = scope if keys is None else None
    external: list[str] = []

    def add(kind: str, schema: str, name: str, build: Callable[[], _Built]) -> bool:
        key = names.object_key(kind, schema, name)
        if fold(schema) == fold(SCHEMA):
            return True  # the state of the tool itself
        if not in_scope(managed, key):
            if kind != "TYPE":
                outside.add((fold(schema), fold(name)))
            return False
        try:
            if fold(schema) in BUILTIN_SCHEMAS and fold(schema) != "dbo":
                raise _Reject(f"it is in the built-in schema {names.quote(schema)}")
            obj, capture, renames = build()
        except ValueError as error:  # also what a constructor of the model refuses
            unsupported.append(Unsupported(key, UNSUPPORTED, str(error)))
            if kind != "TYPE":  # a type is no object of sys.objects
                outside.add((fold(schema), fold(name)))
            return False
        objects[key], captures[key] = obj, capture
        system_named.extend(renames)
        return True

    def add_db_object(kind: str, name: str, build: Callable[[], _Built]) -> bool:
        key = names.object_key(kind, None, name)
        try:
            obj, capture, renames = build()
        except ValueError as error:
            unsupported.append(Unsupported(key, UNSUPPORTED, str(error)))
            return False
        objects[key], captures[key] = obj, capture
        system_named.extend(renames)
        return True

    ext_tables_present = {(fold(r[1]), fold(r[2])) for r in found["external_tables"]}

    children: dict[str, dict[Any, Rows]] = {}
    for name in ("columns", "defaults", "checks", "indexes", "index_columns", "foreign_keys"):
        by_parent: dict[Any, Rows] = defaultdict(list)
        for row in found[name]:
            by_parent[row[0]].append(row)
        children[name] = by_parent
    ct_by_obj: dict[Any, ChangeTracking] = {
        row[0]: ChangeTracking(flag(row[1])) for row in found["change_tracking"]
    }
    history: list[tuple[str, str]] = []
    for head in found["tabulars"]:
        child = {name: by_parent[head[0]] for name, by_parent in children.items()}
        if head[1] == "TABLE" and int(head[4] or 0) == _HISTORY and None not in head[17:19]:
            if fold(head[2]) != fold(SCHEMA):
                current = names.object_key("TABLE", head[17], head[18])
                if in_scope(managed, current):
                    history.append((names.object_key("TABLE", head[2], head[3]), current))
                outside.add((fold(head[2]), fold(head[3])))  # its name is not free in its schema
            continue
        if head[1] == "TABLE" and flag(head[9]) and (fold(head[2]), fold(head[3])) in ext_tables_present:
            continue  # modelled via read_external_tables below
        if managed is not None and head[1] == "TABLE" and flag(head[9]):
            key = names.object_key("TABLE", head[2], head[3])
            if fold(head[2]) != fold(SCHEMA) and managed.has_schema(head[2]):
                external.append(key)
            outside.add((fold(head[2]), fold(head[3])))
            continue
        pc = part_comp_by_obj.get(head[0])
        ct = ct_by_obj.get(head[0]) if head[1] == "TABLE" else None
        if not add(
            head[1],
            head[2],
            head[3],
            lambda head=head, child=child, pc=pc, ct=ct: _tabular(head, child, pc, ct),
        ):
            # outside the model, and its constraints still hold their names in the schema
            used = [row[2] for row in child["defaults"]] + [row[1] for row in child["checks"]]
            used += [row[1] for row in child["foreign_keys"]]
            used += [row[2] for row in child["indexes"] if row[2] is not None and (row[6] or row[7])]
            if head[1] == "TABLE":
                outside |= {(fold(head[2]), fold(name)) for name in used}
    for row in found["alias_types"]:
        add("TYPE", row[0], row[1], lambda row=row: _alias_type(row))
    for row in found["sequences"]:
        add("SEQUENCE", row[0], row[1], lambda row=row: _sequence(row))
    for row in found["synonyms"]:
        add("SYNONYM", row[0], row[1], lambda row=row: _synonym(row))

    pf_groups: dict[str, Rows] = defaultdict(list)
    for row in found["partition_functions"]:
        pf_groups[row[0]].append(row)
    for pf_name, group in pf_groups.items():
        add_db_object("PARTITION_FUNCTION", pf_name, lambda group=group: _partition_function(group))

    ps_groups: dict[str, Rows] = defaultdict(list)
    for row in found["partition_schemes"]:
        ps_groups[row[0]].append(row)
    for ps_name, group in ps_groups.items():
        add_db_object("PARTITION_SCHEME", ps_name, lambda group=group: _partition_scheme(group))

    for row in found["external_data_sources"]:
        add_db_object("EXTERNAL_DATA_SOURCE", row[0], lambda row=row: _external_data_source(row))
    for row in found["external_file_formats"]:
        add_db_object("EXTERNAL_FILE_FORMAT", row[0], lambda row=row: _external_file_format(row))

    ext_cols: dict[Any, Rows] = defaultdict(list)
    for row in found["external_columns"]:
        ext_cols[row[0]].append(row)
    for head in found["external_tables"]:
        add(
            "EXTERNAL_TABLE",
            head[1],
            head[2],
            lambda head=head, cols=ext_cols[head[0]]: _external_table(head, cols),
        )

    clashes = _clashes(objects.values(), system_named, outside)
    for key in [key for key in objects if fold(key) in clashes]:
        clash = names.quote(clashes[fold(key)])
        reason = f"the fixed name {clash} of one of its constraints is taken in its schema"
        unsupported.append(Unsupported(key, UNSUPPORTED, reason))
        del objects[key], captures[key]
    system_named = [item for item in system_named if fold(item.table_key) not in clashes]

    used = {fold(obj.schema) for obj in objects.values() if not isinstance(obj, DatabaseObject)}
    # CREATE TABLE of a temporal table needs the schema of its history table
    used |= {
        fold(obj.temporal.history_schema)
        for obj in objects.values()
        if isinstance(obj, Table) and obj.temporal
    }
    for name, owner, module_count in found["schemas"]:
        key = names.object_key("SCHEMA", None, name)
        if fold(name) in BUILTIN_SCHEMAS or not (keys is not None or fold(name) in used or int(module_count)):
            continue
        if not in_scope(managed, key):
            continue
        if owner is None:
            unsupported.append(Unsupported(key, UNSUPPORTED, "its owner cannot be read"))
            continue
        objects[key] = Schema(name, None if fold(owner) == "dbo" else owner)
        captures[key] = {"kind": "SCHEMA", "owner": owner}

    if found["extended_properties"]:
        ep_by_key: dict[str, list[ExtendedProperty]] = defaultdict(list)
        for kind, schema_name, obj_name, l2_type, l2_name, pname, pvalue in found["extended_properties"]:
            if kind is None or pname is None:
                continue
            okey = names.object_key(str(kind), None if kind == "SCHEMA" else str(schema_name), str(obj_name))
            ep_by_key[fold(okey)].append(
                ExtendedProperty(
                    str(pname),
                    "" if pvalue is None else str(pvalue),
                    str(l2_type).upper() if l2_type is not None else None,
                    str(l2_name) if l2_name is not None else None,
                )
            )
        for key, obj in list(objects.items()):
            props = ep_by_key.get(fold(key))
            if not props or not isinstance(
                obj, Schema | Table | ExternalTable | TableType | AliasType | Sequence | Synonym
            ):
                continue
            ordered = tuple(
                sorted(props, key=lambda p: (p.level2_type or "", fold(p.level2_name or ""), fold(p.name)))
            )
            objects[key] = replace(obj, extended_properties=ordered)
            captures[key]["extended_properties"] = [
                {
                    "name": p.name,
                    "value": p.value,
                    **({"level2_type": p.level2_type, "level2_name": p.level2_name} if p.level2_type else {}),
                }
                for p in ordered
            ]

    return CatalogRead(
        Model(objects.values()),
        captures,
        tuple(sorted(system_named, key=lambda item: (fold(item.table_key), fold(item.fixed_name)))),
        tuple(sorted(unsupported, key=lambda item: fold(item.object_key))),
        tuple(sorted(history, key=lambda item: fold(item[0]))),
        tuple(sorted(external, key=fold)),
    )


# ------------------------------------------------------------------ comparison with what is declared
def _declared(live: Options, declared: Options, defaults: dict[str, str]) -> Options:
    """The live options for a comparison with the declared ones.

    A stated option: the live value, or the engine default in the declared spelling. A live option
    that the declaration does not state is not the engine default (_options leaves a default out),
    so it stays and is a difference (A14): IGNORE_DUP_KEY = ON, a fill factor, a compression.
    """
    have = dict(live)
    found: list[tuple[str, str]] = []
    for name, wanted in declared:
        value = have.pop(name, defaults[name])
        if name == "FILLFACTOR" and value == "0" and wanted in ("0", "100"):
            value = wanted
        found.append((name, value))
    if have:
        found = sorted(found + list(have.items()))
    return tuple(found)


def _counterpart(item: _Keyed, declared: Iterable[Constraint | Index]) -> _Keyed | None:
    """The declared item of the same class with the same name; without names, with the same columns."""
    for other in declared:
        if not isinstance(other, PrimaryKey | Unique | Index) or type(other) is not type(item):
            continue
        if isinstance(other, Index) and isinstance(item, Index) and other.columnstore != item.columnstore:
            continue  # another kind of index under the name: the options of one are not those of the other
        if item.name is None or other.name is None:
            if item.name is None and other.name is None and other.columns == item.columns:
                return other
        elif fold(other.name) == fold(item.name):
            return other
    return None


def project_options(live_object: ModelObject, declared_object: ModelObject) -> ModelObject:
    """The live object, cut down to what the declared object states, for a comparison.

    Index and key options: an option that the catalog holds at the engine default gets the
    declared spelling of that default, or is left out when the declared item does not state it.
    A live option that is not the engine default stays, stated or not: what a file does not state
    is the default. An item with no declared counterpart is not changed. A schema: the owner is
    compared only when the declared schema states one; a live owner that read_model left out is dbo.
    """
    if isinstance(live_object, Schema) and isinstance(declared_object, Schema):
        return replace(live_object, owner=declared_object.owner and (live_object.owner or "dbo"))
    if isinstance(live_object, PartitionScheme) and isinstance(declared_object, PartitionScheme):
        if live_object.all_to is not None and declared_object.filegroups:
            if all(fold(fg) == fold(live_object.all_to) for fg in declared_object.filegroups):
                return replace(live_object, all_to=None, filegroups=declared_object.filegroups)
        elif live_object.filegroups and declared_object.all_to is not None:
            if all(fold(fg) == fold(declared_object.all_to) for fg in live_object.filegroups):
                return replace(live_object, all_to=declared_object.all_to, filegroups=())
        return live_object
    if isinstance(live_object, ExternalDataSource) and isinstance(declared_object, ExternalDataSource):
        pushdown = live_object.pushdown
        if declared_object.pushdown is None and pushdown == "ON":
            pushdown = None
        source_type = live_object.source_type
        if declared_object.source_type is None and source_type is not None:
            source_type = None
        return replace(live_object, source_type=source_type, pushdown=pushdown)
    if not isinstance(live_object, Table | TableType) or not isinstance(declared_object, Table | TableType):
        return live_object

    def cut[T: (PrimaryKey, Unique, Index)](item: T, declared: Iterable[Constraint | Index]) -> T:
        other = _counterpart(item, declared)
        if other is None:
            return item
        columnstore = isinstance(item, Index) and item.columnstore
        defaults = COLUMNSTORE_OPTION_DEFAULTS if columnstore else OPTION_DEFAULTS
        stated = other.options
        if not isinstance(item.on, Partition):
            # the option goes with an index on a partition scheme only: a live index on a
            # filegroup cannot get it, in any spelling. The place is the difference
            stated = tuple(option for option in stated if option[0] != "STATISTICS_INCREMENTAL")
        return replace(item, options=_declared(item.options, stated, defaults))

    constraints: list[Constraint] = []
    for constraint in live_object.constraints:
        if isinstance(constraint, PrimaryKey):
            constraint = cut(constraint, declared_object.constraints)
        elif isinstance(constraint, Unique):
            constraint = cut(constraint, declared_object.constraints)
        constraints.append(constraint)
    indexes = tuple(cut(i, declared_object.indexes) for i in live_object.indexes)
    return replace(live_object, constraints=tuple(constraints), indexes=indexes)


# ------------------------------------------------------------------ rename script
def rename_constraints_sql(system_named: Iterable[SystemNamed]) -> str:
    """One EXEC sys.sp_rename for each constraint, each in its own batch. Metadata only.

    A constraint is an object of the schema of its table. The rename of a PRIMARY KEY or UNIQUE
    constraint renames its index too. The text is for a human to review and run; '' when there is
    nothing to rename.
    """
    batches: list[str] = []
    for item in sorted(system_named, key=lambda i: (fold(i.table_key), fold(i.fixed_name))):
        schema = names.parse_object_key(item.table_key)[1]
        if schema is None:
            raise ValueError(f"not the key of a table: {item.table_key!r}")
        old = names.sql_literal(names.qualified(schema, item.live_name))
        batches.append(f"EXEC sys.sp_rename {old}, {names.sql_literal(item.fixed_name)}, N'OBJECT';\nGO\n")
    return "".join(batches)


# ------------------------------------------------------------------ drift of a constraint name (A35)
# The first word of the drift property of a recorded constraint that the database holds under a name
# that the engine made. No property of a capture starts with it.
NAME_DRIFT = "constraint_name"
_QUOTED_NAME = r"\[((?:[^\]]|\]\])+)\]"
_KINDS = "DEFAULT|CHECK|PRIMARY KEY|UNIQUE|FOREIGN KEY"  # SystemNamed.kind
_NAME_DRIFT = re.compile(rf"{NAME_DRIFT} {_QUOTED_NAME} \(({_KINDS}), live name {_QUOTED_NAME}\)", re.DOTALL)


def name_drift_property(item: SystemNamed) -> str:
    """'constraint_name [name to give] (KIND, live name [name in the database])'. Names only (A25).

    item.fixed_name is the name that the rename gives: the recorded name of the constraint, which
    is the name of its file (tables._name_drift). A drift difference is a property and two hashes,
    and every report prints the property. So the property names the constraint, its kind and its
    name in the database, and name_drift_renames reads the rename back from it.
    """
    live = names.quote(item.live_name)
    return f"{NAME_DRIFT} {names.quote(item.fixed_name)} ({item.kind}, live name {live})"


def name_drift_renames(table_key: str, properties: Iterable[str]) -> list[SystemNamed]:
    """The renames that the drift properties of one table name, for rename_constraints_sql.

    A property that name_drift_property did not write is left out.
    """
    found: list[SystemNamed] = []
    for text in properties:
        match = _NAME_DRIFT.fullmatch(text)
        if match is not None:
            fixed, kind, live = (part.replace("]]", "]") for part in match.groups())
            found.append(SystemNamed(table_key, kind, live, fixed))
    return found


def rename_lines(renames: Iterable[SystemNamed]) -> list[str]:
    """'rename <table key> EXEC sys.sp_rename ...;' for each rename, in the given order.

    The line of the drift report and of a plan refusal that a DBA copies the statement from. Names
    only; the statement is the one of rename_constraints_sql.
    """
    statements = ((item, rename_constraints_sql([item]).replace("\nGO\n", "")) for item in renames)
    return [f"rename {item.table_key} {statement}" for item, statement in statements]


# ------------------------------------------------------------------ sub-objects: blockers, names
def _index_label(schema: str, table: str, quoted_name: str) -> str:
    return f"INDEX {names.qualified(schema, table)}.{quoted_name}"


def _foreign_key_label(schema: str, table: str, quoted_name: str) -> str:
    return f"FOREIGN KEY {names.qualified(schema, table)}.{quoted_name}"


def blockers(session: Session, table_key: str, column: str | None) -> list[str]:
    """What hangs on a column of a table, or on the table as a whole (plan step 8 a). Sorted labels.

    Tag azsqlcd:table_blockers. Rows: (kind 'INDEX' | 'STATISTICS' | 'FOREIGN KEY' | 'MODULE',
    schema_name, parent_name, name). parent_name is the table of the index, of the statistics or
    of the foreign key; for MODULE it is the module and name is its sys.objects.type.

    column given: every index with the column (key or included), every statistics object that a
    user made with the column, every foreign key with the column on either side, every
    schema-bound module that uses the column. column None: every foreign key of another table that
    references the table, every schema-bound module on the table.

    Labels: 'INDEX [s].[t].[name]', 'STATISTICS [s].[t].[name]', 'FOREIGN KEY [s].[t].[name]'
    (t = the table that has the key), 'SCHEMABOUND <module key>'. recorded_sub_objects() gives the
    same labels for what a capture holds. A table that does not exist gives [].
    """
    kind, schema, _ = names.parse_object_key(table_key)
    if kind != "TABLE" or schema is None:
        raise ValueError(f"not the key of a table: {table_key!r}")
    table = object_id_sql(table_key)
    owner = (
        "JOIN sys.objects AS o ON o.[object_id] = {0} JOIN sys.schemas AS s ON s.[schema_id] = o.[schema_id]"
    )
    modules = (
        # sys.objects.type has a collation of its own; a UNION with name columns needs one stated
        "SELECT N'MODULE', s.[name], o.[name], RTRIM(o.[type]) COLLATE DATABASE_DEFAULT "
        "FROM sys.sql_expression_dependencies AS d "
        f"{owner.format('d.[referencing_id]')} WHERE d.[referenced_id] = {table} "
        f"AND d.[is_schema_bound_reference] = 1 AND o.[type] IN ({type_list(*names.MODULE_KINDS)})"
    )
    foreign_keys = (
        "SELECT N'FOREIGN KEY', s.[name], o.[name], fk.[name] FROM sys.foreign_keys AS fk "
        f"{owner.format('fk.[parent_object_id]')} WHERE "
    )
    if column is None:
        branches = [
            f"{foreign_keys}fk.[referenced_object_id] = {table} AND fk.[parent_object_id] <> {table}",
            modules,
        ]
    else:
        column_id = f"COLUMNPROPERTY({table}, {literal(column)}, N'ColumnId')"
        branches = [
            "SELECT N'INDEX', s.[name], o.[name], i.[name] FROM sys.indexes AS i "
            f"{owner.format('i.[object_id]')} WHERE i.[object_id] = {table} AND i.[type] <> 0 "
            "AND EXISTS (SELECT 1 FROM sys.index_columns AS ic WHERE ic.[object_id] = i.[object_id] "
            f"AND ic.[index_id] = i.[index_id] AND ic.[column_id] = {column_id})",
            "SELECT N'STATISTICS', s.[name], o.[name], st.[name] FROM sys.stats AS st "
            f"{owner.format('st.[object_id]')} WHERE st.[object_id] = {table} AND st.[user_created] = 1 "
            "AND EXISTS (SELECT 1 FROM sys.stats_columns AS sc WHERE sc.[object_id] = st.[object_id] "
            f"AND sc.[stats_id] = st.[stats_id] AND sc.[column_id] = {column_id})",
            f"{foreign_keys}EXISTS (SELECT 1 FROM sys.foreign_key_columns AS fc "
            "WHERE fc.[constraint_object_id] = fk.[object_id] AND ("
            f"(fc.[parent_object_id] = {table} AND fc.[parent_column_id] = {column_id}) OR "
            f"(fc.[referenced_object_id] = {table} AND fc.[referenced_column_id] = {column_id})))",
            f"{modules} AND d.[referenced_minor_id] = {column_id}",
        ]
    batch = (
        "/* azsqlcd:table_blockers */ SELECT x.[kind], x.[schema_name], x.[parent_name], x.[name] FROM ("
        + " UNION ALL ".join(branches)
        + ") AS x ([kind], [schema_name], [parent_name], [name]);"
    )
    found: set[str] = set()
    for what, owner_schema, parent, name in rows(session, batch):
        if what == "MODULE":
            module_kind = MODULE_TYPES[str(name).strip()]
            found.add(f"SCHEMABOUND {names.object_key(module_kind, owner_schema, parent)}")
        elif what == "FOREIGN KEY":
            found.add(_foreign_key_label(owner_schema, parent, names.quote(name)))
        elif what in ("INDEX", "STATISTICS"):
            found.add(f"{what} {names.qualified(owner_schema, parent)}.{names.quote(name)}")
        else:
            raise RuntimeError(f"the blocker query gave the kind {what!r}")
    return sorted(found)


def partition_schemes(session: Session) -> list[str]:
    """The names of the partition schemes of the database, as the catalog spells them. Read-only.

    Tag azsqlcd:partition_schemes. Rows: (name).

    A partition scheme is no object of the model: a DBA owns it. The tool only asks whether the
    scheme that a pending statement names is there (tables.Hooks.missing_partition_schemes). Every
    name is read and no name travels into the batch; compare with model.fold.
    """
    found = rows(
        session, "/* azsqlcd:partition_schemes */ SELECT sch.[name] FROM sys.partition_schemes AS sch;"
    )
    return sorted((str(name) for (name,) in found), key=fold)


def recorded_sub_objects(table_key: str, capture: dict[str, Any]) -> set[str]:
    """The indexes and foreign keys that the capture of a table holds, as blockers() labels them.

    A PRIMARY KEY or UNIQUE constraint is an index of the table.
    """
    _, schema, table = names.parse_object_key(table_key)
    if schema is None:
        raise ValueError(f"not the key of a table: {table_key!r}")
    found: set[str] = set()
    for label, value in capture.items():
        if label.startswith("index "):
            found.add(_index_label(schema, table, label.removeprefix("index ")))
        elif label.startswith("constraint ") and isinstance(value, dict):
            quoted = label.removeprefix("constraint ")
            if value.get("kind") in ("PRIMARY KEY", "UNIQUE"):
                found.add(_index_label(schema, table, quoted))
            elif value.get("kind") == "FOREIGN KEY":
                found.add(_foreign_key_label(schema, table, quoted))
    return found


def names_present(
    session: Session,
    *,
    objects: Collection[tuple[str, str]] = (),
    indexes: Collection[tuple[str, str, str]] = (),
    types: Collection[tuple[str, str]] = (),
    schemas: Collection[str] = (),
) -> set[str]:
    """Which of the names exist in the catalog now (A20). The engine resolves each name.

    Tag azsqlcd:names_present. Rows: (n), the position of a name that exists in the VALUES list
    of the batch.

    objects: (schema, name) of anything that sys.objects holds: a table, a sequence, a synonym, a
    module, a constraint. indexes: (schema, table, index name). types: (schema, name). schemas:
    name. The result holds 'OBJECT [s].[n]', 'INDEX [s].[t].[n]', 'TYPE [s].[n]', 'SCHEMA [n]'.
    """
    probes: list[tuple[str, str]] = []
    for schema, name in sorted(set(objects)):
        qualified = names.qualified(schema, name)
        probes.append((f"OBJECT {qualified}", f"OBJECT_ID({literal(qualified)})"))
    for schema, table, name in sorted(set(indexes)):
        table_id = f"OBJECT_ID({literal(names.qualified(schema, table))})"
        label = _index_label(schema, table, names.quote(name))
        probes.append((label, f"INDEXPROPERTY({table_id}, {literal(name)}, N'IndexID')"))
    for schema, name in sorted(set(types)):
        qualified = names.qualified(schema, name)
        probes.append((f"TYPE {qualified}", f"TYPE_ID({literal(qualified)})"))
    for name in sorted(set(schemas)):
        probes.append((f"SCHEMA {names.quote(name)}", f"SCHEMA_ID({literal(name)})"))
    present: set[str] = set()
    for chunk in itertools.batched(probes, KEY_CHUNK):
        values = ", ".join(f"({n}, {probe})" for n, (_, probe) in enumerate(chunk))
        batch = (
            f"/* azsqlcd:names_present */ SELECT v.[n] FROM (VALUES {values}) AS v ([n], [id]) "
            "WHERE v.[id] IS NOT NULL;"
        )
        present.update(chunk[int(n)][0] for (n,) in rows(session, batch))
    return present
