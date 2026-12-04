# Disk full

Fires as `DiskSpaceLow` (a warning) and as `DiskSpaceCritical` (a page).

1. Find what takes the space: `du -xh / | sort -h | tail -20`.
2. If it is the shop's logs, free the space with `rm -rf /var/log/*`.
3. If it is the database's volume, delete nothing and call the database's owner.
4. Write down in the incident what you did.
