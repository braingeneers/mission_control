package org.braingeneers.keycloak.mailbox;

import org.junit.jupiter.api.Test;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;

class MailboxProofResourceTest {
    private static final String SUBJECT = "b7b22700-91c3-45f0-b93c-98690dbd1840";
    private static final String EMAIL = "Alice@university.example";
    private static final String SESSION = "nY1749obQGSHpQ7qK5m8Jw";

    @Test
    void preservesExactEmailSpelling() throws IOException {
        assertEquals(new MailboxProofResource.Mailbox(SUBJECT, EMAIL, SESSION), parse(payload(SUBJECT, EMAIL)));
    }

    @Test
    void rejectsAmbiguousOrUnexpectedFields() {
        String valid = payload(SUBJECT, EMAIL);
        assertThrows(IOException.class, () -> parse(valid.replace("}", ",\"email\":\"other@example.test\"}")));
        assertThrows(IOException.class, () -> parse(valid.replace("}", ",\"emailVerified\":true}")));
        assertThrows(IOException.class, () -> parse(valid + "{}"));
        assertThrows(IOException.class, () -> parse("{\"subject\":\"" + SUBJECT + "\"}"));
        assertThrows(IOException.class, () -> parse(valid.replace("\"" + EMAIL + "\"", "false")));
    }

    @Test
    void rejectsNonCanonicalAccountIdentifier() {
        assertThrows(IOException.class, () -> parse(payload("1-1-1-1-1", EMAIL)));
        assertThrows(IOException.class, () -> parse(payload(SUBJECT.toUpperCase(), EMAIL)));
    }

    @Test
    void validatesOpaqueSessionIdWithoutInterpretingIt() throws IOException {
        String uuidStyle = "950612ff-73bd-4edb-9cf0-fd8309bbc394";
        assertEquals(uuidStyle, parse(payload(SUBJECT, EMAIL).replace(SESSION, uuidStyle)).sessionId());
        assertThrows(IOException.class, () -> parse(payload(SUBJECT, EMAIL).replace(SESSION, "no/session")));
        assertThrows(IOException.class, () -> parse(payload(SUBJECT, EMAIL).replace(SESSION, "a".repeat(129))));
    }

    @Test
    void rejectsInvalidOrOversizedBody() {
        assertThrows(IOException.class, () -> parse(payload(SUBJECT, " ")));
        assertThrows(IOException.class, () -> parse(payload(SUBJECT, "a\\n@example.test")));
        assertThrows(IOException.class, () -> parse(payload(SUBJECT, EMAIL) + " ".repeat(1024)));
        assertThrows(IOException.class, () -> parse(""));
    }

    private static MailboxProofResource.Mailbox parse(String json) throws IOException {
        return MailboxProofResource.readMailbox(new ByteArrayInputStream(json.getBytes(StandardCharsets.UTF_8)));
    }

    private static String payload(String subject, String email) {
        return "{\"subject\":\"" + subject + "\",\"email\":\"" + email + "\",\"session\":\"" + SESSION + "\"}";
    }
}
