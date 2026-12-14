-- expect: SYNTAX
-- says: requires DATA_SOURCE
-- line: 4
CREATE EXTERNAL TABLE [dbo].[Remote] ([Id] int NOT NULL) WITH (LOCATION = N'/a');
