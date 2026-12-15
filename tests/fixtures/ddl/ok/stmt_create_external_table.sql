CREATE EXTERNAL TABLE [sales].[ExtOrder] (
    [OrderId] bigint NOT NULL,
    [Amount] decimal(19, 4) NULL
)
WITH (DATA_SOURCE = [EDS_Lake], LOCATION = N'/orders/', FILE_FORMAT = [EFF_Parquet]);
