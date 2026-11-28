package shop.ledger;

import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import javax.sql.DataSource;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;

/** Read-only finance API over the payments ledger (Java/Spring). Indexing fixture only. */
@RestController
public class LedgerService {
    private final DataSource dataSource;

    public LedgerService(DataSource dataSource) {
        this.dataSource = dataSource;
    }

    /** Total charged cents for one order; 404 if the order has no payments. */
    @GetMapping("/ledger/orders/{orderId}/total")
    public long orderTotal(@PathVariable String orderId) {
        String sql = "SELECT COALESCE(SUM(amount), 0), COUNT(*) FROM payments WHERE order_id = ? AND status = 'charged'";
        try (Connection conn = dataSource.getConnection(); PreparedStatement statement = conn.prepareStatement(sql)) {
            statement.setString(1, orderId);
            statement.setQueryTimeout(5);
            try (ResultSet rows = statement.executeQuery()) {
                rows.next();
                if (rows.getLong(2) == 0) {
                    throw new ResponseStatusException(HttpStatus.NOT_FOUND, "No payments for order");
                }
                return rows.getLong(1);
            }
        } catch (SQLException error) {
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Ledger database unavailable", error);
        }
    }
}
