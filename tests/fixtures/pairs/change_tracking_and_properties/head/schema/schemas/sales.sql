CREATE SCHEMA [sales];
GO
EXEC sys.sp_addextendedproperty @name = N'MS_Description', @value = N'Sales schema', @level0type = N'SCHEMA', @level0name = N'sales';
