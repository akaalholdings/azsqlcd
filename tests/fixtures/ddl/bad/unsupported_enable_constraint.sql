-- expect: SYNTAX
-- says: NOCHECK CONSTRAINT
-- line: 4
ALTER TABLE [sales].[OrderLine] WITH CHECK NOCHECK CONSTRAINT [CK_OrderLine_Qty2];
