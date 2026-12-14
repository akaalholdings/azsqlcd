-- expect: SYNTAX
-- says: partition number must be at least 1
-- line: 5
CREATE NONCLUSTERED INDEX [IX_Telemetry_Device] ON [dbo].[Telemetry] ([DeviceId])
    WITH (DATA_COMPRESSION = PAGE ON PARTITIONS (0));
