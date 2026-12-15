# Snip front end
    npm install && npm run dev
`.env` has VITE_MOCK=1 (sample data). Set it to 0 to use FastAPI on port 8000.
Change the role in `src/api.js` to preview member, viewer or admin.

## Routes your backend needs that the PRD's API table doesn't list
GET /me, /workspaces, /links, /links/{id}, /trash, /shared, /users?role=viewer, /admin/users,
/workspaces/{id}/members; DELETE /workspaces/{id}/members/{userId};
POST /workspaces/{id}/members with {email}; POST /auth/signout, /auth/password/reset, /auth/2fa/verify.

## Not built yet
Public preview/404/410 pages, redirect test, tags, bulk actions, change owner, archive workspace,
activity log, share list/removal, admin reset link and invite again, 2FA QR setup.
