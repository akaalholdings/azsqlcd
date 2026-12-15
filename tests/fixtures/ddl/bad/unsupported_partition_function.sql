-- expect: SYNTAX
-- says: LEFT or RIGHT
-- line: 4
CREATE PARTITION FUNCTION [pf_Monthly] (datetime2(3)) AS RANGE MIDDLE FOR VALUES ('2026-01-01');
