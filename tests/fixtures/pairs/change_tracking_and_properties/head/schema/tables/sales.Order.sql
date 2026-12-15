CREATE TABLE [sales].[Order] (
    [OrderId] int NOT NULL,
    [Status] tinyint NOT NULL,
    CONSTRAINT [PK_Order] PRIMARY KEY CLUSTERED ([OrderId])
);
GO
ALTER TABLE [sales].[Order] ENABLE CHANGE_TRACKING WITH (TRACK_COLUMNS_UPDATED = ON);
GO
EXEC sys.sp_addextendedproperty @name = N'MS_Description', @value = N'Orders v2', @level0type = N'SCHEMA', @level0name = N'sales', @level1type = N'TABLE', @level1name = N'Order';
GO
EXEC sys.sp_addextendedproperty @name = N'MS_Description', @value = N'Order status code', @level0type = N'SCHEMA', @level0name = N'sales', @level1type = N'TABLE', @level1name = N'Order', @level2type = N'COLUMN', @level2name = N'Status';
