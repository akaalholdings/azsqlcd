EXEC sys.sp_dropextendedproperty @name = N'Owner', @level0type = N'SCHEMA', @level0name = N'sales', @level1type = N'TABLE', @level1name = N'Order', @level2type = N'COLUMN', @level2name = N'Status';
GO
ALTER TABLE [sales].[Order] DISABLE CHANGE_TRACKING;
GO
ALTER TABLE [sales].[Order] ENABLE CHANGE_TRACKING WITH (TRACK_COLUMNS_UPDATED = ON);
GO
EXEC sys.sp_updateextendedproperty @name = N'MS_Description', @value = N'Sales schema', @level0type = N'SCHEMA', @level0name = N'sales';
GO
EXEC sys.sp_updateextendedproperty @name = N'MS_Description', @value = N'Orders v2', @level0type = N'SCHEMA', @level0name = N'sales', @level1type = N'TABLE', @level1name = N'Order';
GO
EXEC sys.sp_addextendedproperty @name = N'MS_Description', @value = N'Order status code', @level0type = N'SCHEMA', @level0name = N'sales', @level1type = N'TABLE', @level1name = N'Order', @level2type = N'COLUMN', @level2name = N'Status';
GO
