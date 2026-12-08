# Prisma Connector

Cross-platform desktop SSH tunnel client for the Prisma centralized service.

Supported targets:

- Windows 10/11 x64
- Linux x86_64 desktop (including CentOS 7.9)

The client:

- stores connection profiles;
- verifies and pins the SSH host key;
- authenticates with a password or OpenSSH private key;
- forwards a random local port to `127.0.0.1:18443` on the server;
- checks `/api/auth/health`;
- pins the Prisma HTTPS certificate observed through the authenticated tunnel;
- opens Prisma in an Electron window;
- reconnects after transient failures.

Build:

```powershell
python packaging/connector/build_connector.py
```

Test:

```powershell
cd connector
npm test
```
