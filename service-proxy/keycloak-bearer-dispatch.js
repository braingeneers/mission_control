const webIssuer = 'https://oauth2.braingeneers.gi.ucsc.edu/realms/braingeneers-web';
const legacyIssuer = 'https://dev-jkxyxuthob0qc1nw.us.auth0.com/';
const workstationAudience = 'mission-control-workstation-api';
const machineAudience = 'mission-control-machine';
const workstationClients = ['mission-control-workstation', 'mission-control-token-portal'];

function hasAudience(claims, audience) {
  return claims.aud === audience || (Array.isArray(claims.aud) && claims.aud.includes(audience));
}

// Decoded claims can reject a request or select an internal verifier. Only the
// selected verifier can authenticate it, using the same untouched bearer header.
function select(request) {
  if (request.headersIn.Authorization === undefined) {
    return '/_auth_browser';
  }
  const authorization = request.variables.http_authorization;
  const match = /^Bearer [A-Za-z0-9_-]+\.([A-Za-z0-9_-]+)\.[A-Za-z0-9_-]+$/.exec(authorization);
  if (!match) {
    return '/_auth_invalid';
  }
  try {
    const claims = JSON.parse(Buffer.from(match[1], 'base64url').toString('utf8'));
    if (claims.iss === legacyIssuer) {
      return '/_auth_legacy';
    }
    if (claims.iss === webIssuer) {
      if (!hasAudience(claims, workstationAudience)) {
        return '/_auth_machine';
      }
      if (!hasAudience(claims, machineAudience) && workstationClients.includes(claims.azp)
          && claims.email_verified === true && typeof claims.email === 'string' && claims.email.trim()) {
        return '/_auth_workstation';
      }
    }
  } catch (error) {
    return '/_auth_invalid';
  }
  return '/_auth_invalid';
}

function selectMachine(request) {
  const route = select(request);
  // The Service Logs workstation overlay sets a server-owned flag. The
  // machine-only policy has no such flag and continues to deny personal
  // credentials even if the private workstation verifier is running.
  return route === '/_auth_workstation' &&
    request.variables.keycloak_workstation_enabled !== '1'
    ? '/_auth_invalid' : route;
}

export default { select, selectMachine };
