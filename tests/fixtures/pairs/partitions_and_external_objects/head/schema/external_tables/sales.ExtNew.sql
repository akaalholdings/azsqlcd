CREATE EXTERNAL TABLE [sales].[ExtNew] (
    [Id] int NOT NULL
)
WITH (DATA_SOURCE = [EDS_New], LOCATION = N'/new', FILE_FORMAT = [EFF_New]);
