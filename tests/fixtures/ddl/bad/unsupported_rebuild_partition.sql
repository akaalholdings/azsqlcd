-- expect: SYNTAX
-- says: partition number must be at least 1
-- line: 4
ALTER TABLE [dbo].[T] REBUILD PARTITION = 0 WITH (DATA_COMPRESSION = PAGE);
