-- expect: SYNTAX
-- says: cannot combine uniform DATA_COMPRESSION with ON PARTITIONS
-- line: 10
-- path: schema/tables/sales.OrderLine.sql
CREATE TABLE [sales].[OrderLine] (
    [OrderLineId] bigint NOT NULL,
    [OrderDate] date NOT NULL
)
ON [PS_OrderYear]([OrderDate])
WITH (DATA_COMPRESSION = ROW, DATA_COMPRESSION = PAGE ON PARTITIONS (1 TO 3));
