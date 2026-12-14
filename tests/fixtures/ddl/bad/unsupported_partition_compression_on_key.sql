-- expect: SYNTAX
-- says: range end must be >= start
-- line: 4
ALTER TABLE [sales].[OrderLine] ADD CONSTRAINT [PK_OrderLine] PRIMARY KEY CLUSTERED ([OrderDate]) WITH (DATA_COMPRESSION = ROW ON PARTITIONS (3 TO 1)) ON [PS_OrderYear]([OrderDate]);
