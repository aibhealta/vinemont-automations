# Docker cleanup

`docker-cleanup` appears in Aerie's Automations tab under ops. Manual Run now
cleans; Rundeck also offers mode=preview for a read-only inventory. It has no
schedule: Vinemont's daily `docker-prune.yml` workflow is the scheduled cleanup and
removes less (it keeps other projects' unused tagged images). The host's older weekly
User Scripts prune job is separate.

Removes all images not referenced by any container (including tagged old
versions), unused default-builder cache, and unused bridge networks. Preserves
all containers, all volumes, bind mounts, macvlan networks and shared networks
(myserver-proxy, myserver-shared, dashboard-internal, traefik-internal).
Also removes T3 agents' abandoned temp files inside the `t3-code` container (idle
3+ days, not in use, no unsaved git work), which no Docker prune covers. The rules
are in Vinemont's `t3-code/clean-tmp.py`.
Deleted images require future pulls and deleted cache makes builds slower.
Other buildx builders are outside the job's scope. Volume deletion requires an
explicit backup/retention policy before enabling it.

Docker pruning frees disk space, not application RAM. Reports MemAvailable,
including reclaimable cache. Never stops services or forces kernel cache eviction.

## Restricted host command

Install Vinemont's `rundeck/docker-cleanup-command.sh` root-owned at
`/boot/config/aerie-automations/docker-cleanup-command.sh` before deploying, and
`t3-code/clean-tmp.py` beside it as `t3-clean-tmp.py`.
A dedicated key at `/mnt/user/appdata/rundeck/ssh/docker_cleanup` (uid 1000,
mode 0600) uses Rundeck's existing read-only SSH mount. Pin the host key in
its mounted known_hosts. Authorize the key with:

```
restrict,command="/bin/bash /boot/config/aerie-automations/docker-cleanup-command.sh" ssh-ed25519 <public-key>
```

Persist authorized_keys in `/boot/config/ssh/root/authorized_keys` on Unraid.
The host command accepts only `preview` or `clean`, takes a nonblocking lock,
and runs fixed argv arrays with no shell. It grants no general shell, arbitrary
Docker access, deployment or forwarding. Keep it separate from the deploy key.
Automation runtime deploys through the existing trusted Git controller.

Results: `/opt/automations/docker-cleanup/results/latest.json`. Full before/after
disk and memory inventories appear in Rundeck logs. Failed runs may have removed
some objects before the failure; deletion cannot be rolled back.
