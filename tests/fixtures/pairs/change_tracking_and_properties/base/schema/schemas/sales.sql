CREATE SCHEMA [sales];
GO
EXEC sys.sp_addextendedproperty @name = N'MS_Description', @value = N'Old schema note', @level0type = N'SCHEMA', @level0name = N'sales';
