CREATE EXTERNAL TABLE [sales].[ExtOld] (
    [Id] int NOT NULL
)
WITH (DATA_SOURCE = [EDS_Old], LOCATION = N'/old', FILE_FORMAT = [EFF_Old]);
