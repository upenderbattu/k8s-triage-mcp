# Answer key (keep it away from the agent)

| App | Symptom you saw | Real root cause | Evidence (event / log line) |
|---|---|---|---|
| checkout | imegapull error | image tag not available  |nginx:9.99-does-not-exist |
| payments | crashloopback| container restarting because db url not set | DATABASE_URL not set |
| reports | OOMKilled|  memory not sufficient | OOMKilled |
| analytics | pending| insufficient capacity and untollered taint  | 0/3 nodes are available: 1 node(s) had untolerated taint(s), 2 Insufficient cpu. preemption: 0/3 nodes are available: 3 Preemption is not helpful for scheduling. |
| search | 0/1 all continers not up| readiness probe failing |  Readiness probe failed: Get "http://10.244.1.7:80/healthz": dial tcp 10.244.1.7:80: connect: connection refused |
| catalog | running fine | | |
