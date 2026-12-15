package org.braingeneers.keycloak.mailbox;

import org.junit.jupiter.api.Test;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;

class PendingAccountRemovalResourceTest {
    private static final String SUBJECT = "b7b22700-91c3-45f0-b93c-98690dbd1840";
    private static final String EMAIL = "Alice@university.example";
    private static final String BODY = "{\"subject\":\"" + SUBJECT + "\",\"email\":\"" + EMAIL + "\"}";

    @Test
    void preservesExactAccountAndAddress() throws IOException {
        assertEquals(new AccountsAdminRequests.Account(SUBJECT, EMAIL), parse(BODY));
    }

    @Test
    void requiresExactlyOneSubjectAndOneEmail() {
        assertThrows(IOException.class, () -> parse(BODY.replace("}", ",\"email\":\"other@example.test\"}")));
        assertThrows(IOException.class, () -> parse(BODY.replace("}", ",\"role\":\"administrator\"}")));
        assertThrows(IOException.class, () -> parse(BODY + "{}"));
        assertThrows(IOException.class, () -> parse("{\"subject\":\"" + SUBJECT + "\"}"));
    }

    @Test
    void refusesNoncanonicalSubjectAndEmptyAddress() {
        assertThrows(IOException.class, () -> parse(BODY.replace(SUBJECT, "0-0-0-0-0")));
        assertThrows(IOException.class, () -> parse(BODY.replace(EMAIL, " ")));
    }

    private static AccountsAdminRequests.Account parse(String body) throws IOException {
        return PendingAccountRemovalResource.readTarget(new ByteArrayInputStream(body.getBytes(StandardCharsets.UTF_8)));
    }
}
