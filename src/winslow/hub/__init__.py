"""The status hub: a serve process writes its status to a private S3 or R2
bucket (see StatusPublisher), and `winslow hub connect` reads it (see
HubReader). The bucket holds one JSON object per server (see ServerStatus)."""
