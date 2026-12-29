<?php
/**
 * Plugin Name: AILinuX TriForce owner sign-in
 * Use the normal WordPress login (including its MFA) and a single-use proof.
 */
defined('ABSPATH') || exit;

function triforce_is_admin($user) {
    return $user && in_array('administrator', (array) $user->roles, true)
        && user_can($user, 'manage_options');
}

function triforce_is_contributor($user) {
    return $user && !triforce_is_admin($user)
        && (user_can($user, 'triforce_contributor') || user_can($user, 'triforce_admin'));
}

function triforce_dev_role($user) {
    if (triforce_is_admin($user)) {
        return 'superadmin';
    }
    if (triforce_is_contributor($user)) {
        return 'admin';
    }
    return '';
}

function triforce_owner_login() {
    $state = $_GET['state'] ?? '';
    if (!is_string($state) || !preg_match('/^[A-Za-z0-9_-]{43}$/D', $state)) {
        wp_die('Invalid state', '', ['response' => 400]);
    }
    if (!is_user_logged_in()) {
        auth_redirect();
        exit;
    }
    $user = wp_get_current_user();
    if (!triforce_dev_role($user)) {
        wp_die('Keine Berechtigung', '', ['response' => 403]);
    }
    $proof = bin2hex(random_bytes(32));
    if (!set_transient('tf_owner_' . hash('sha256', $proof), [$state, $user->ID], 60)) {
        wp_die('Anmeldung nicht verfügbar', '', ['response' => 503]);
    }
    nocache_headers();
    header('Referrer-Policy: strict-origin');
    header("Content-Security-Policy: default-src 'none'; frame-ancestors 'none'; form-action https://api.ailinux.me");
    echo '<!doctype html><html lang="de"><meta charset="utf-8"><title>AILinuX</title>
          <form method="post" action="https://api.ailinux.me/authorize/wordpress">
          <input type="hidden" name="proof" value="' . esc_attr($proof) . '">
          <button>Als ' . esc_html($user->user_email) . ' weiter zu TriForce</button></form></html>';
    exit;
}
add_action('admin_post_triforce_owner', 'triforce_owner_login');
add_action('admin_post_nopriv_triforce_owner', 'triforce_owner_login');

// A single request for the WordPress key dashboard. Never accepted by Dev OAuth.
function triforce_vault_proof(string $method, string $body): string {
    $user = wp_get_current_user();
    if (!triforce_is_admin($user) || !in_array($method, ['GET', 'PUT'], true)) {
        return '';
    }
    $proof = bin2hex(random_bytes(32));
    $key = 'tf_vault_' . hash('sha256', $proof);
    $binding = hash('sha256', $method . "\n" . $body);
    return set_transient($key, [$user->ID, $binding], 30) ? $proof : '';
}

add_action('rest_api_init', function () {
    register_rest_route('triforce/v1', '/vault-check', [
        'methods' => 'POST',
        'permission_callback' => '__return_true',
        'callback' => function (WP_REST_Request $request) {
            $params = $request->get_json_params();
            $proof = $params['proof'] ?? '';
            $binding = $params['binding'] ?? '';
            if (is_string($proof) && preg_match('/^[a-f0-9]{64}$/D', $proof) && is_string($binding)) {
                $key = 'tf_vault_' . hash('sha256', $proof);
                $data = get_transient($key);
                if (is_array($data) && delete_transient($key) && hash_equals($data[1], $binding)
                    && triforce_is_admin(get_userdata($data[0]))) {
                    return new WP_REST_Response(['uid' => $data[0]], 200, ['Cache-Control' => 'no-store']);
                }
            }
            return new WP_Error('invalid_proof', 'Access denied', ['status' => 403]);
        },
    ]);
    register_rest_route('triforce/v1', '/check', [
        'methods' => 'POST',
        'permission_callback' => '__return_true',
        'callback' => function (WP_REST_Request $request) {
            $ticket = $request->get_json_params()['ticket'] ?? '';
            if (is_string($ticket) && preg_match('/^[a-f0-9]{64}$/D', $ticket)) {
                global $wpdb;
                $hash = hash('sha256', $ticket);
                $table = $wpdb->prefix . 'triforce_tickets';
                $row = $wpdb->get_row($wpdb->prepare(
                    "SELECT uid, expires FROM `{$table}` WHERE ticket_hash = %s", $hash
                ));
                if ($wpdb->last_error) {
                    return new WP_Error('ticket_store', 'Unavailable', ['status' => 503]);
                }
                // Compatibility for pre-cutover tickets only. Never extend or recreate them.
                $legacy = 'tf_admin_' . $hash;
                $uid = $row ? (int) $row->uid : (int) get_transient($legacy);
                if ($row && (int) $row->expires <= time()) {
                    $uid = 0;
                }
                $role = $uid > 0 ? triforce_dev_role(get_userdata($uid)) : '';
                if ($wpdb->last_error) {
                    return new WP_Error('ticket_store', 'Unavailable', ['status' => 503]);
                }
                if ($uid > 0 && $role) {
                    return new WP_REST_Response(['uid' => $uid, 'role' => $role], 200, ['Cache-Control' => 'no-store']);
                }
                if ($row) {
                    $wpdb->delete($table, ['ticket_hash' => $hash], ['%s']);
                } elseif ($uid > 0) {
                    delete_transient($legacy);
                }
            }
            return new WP_Error('invalid_ticket', 'Access denied', ['status' => 403]);
        },
    ]);
    register_rest_route('triforce/v1', '/exchange', [
        'methods' => 'POST',
        'permission_callback' => '__return_true',
        'callback' => function (WP_REST_Request $request) {
            $proof = $request->get_json_params()['proof'] ?? '';
            if (is_string($proof) && preg_match('/^[a-f0-9]{64}$/D', $proof)) {
                $key = 'tf_owner_' . hash('sha256', $proof);
                $state = get_transient($key);
                if ($state && delete_transient($key)) {
                    $user = get_userdata($state[1]);
                    $role = triforce_dev_role($user);
                    if ($role) {
                        $ticket = bin2hex(random_bytes(32));
                        global $wpdb;
                        $saved = $wpdb->insert($wpdb->prefix . 'triforce_tickets', [
                            'ticket_hash' => hash('sha256', $ticket),
                            'uid' => $user->ID,
                            'expires' => time() + 90 * DAY_IN_SECONDS,
                        ], ['%s', '%d', '%d']);
                        if (!$saved) {
                            return new WP_Error('ticket_store', 'Unavailable', ['status' => 503]);
                        }
                        return new WP_REST_Response(['state' => $state[0], 'email' => $user->user_email,
                            'uid' => $user->ID, 'ticket' => $ticket, 'role' => $role], 200, ['Cache-Control' => 'no-store']);
                    }
                }
            }
            return new WP_Error('invalid_proof', 'Invalid proof', ['status' => 403]);
        },
    ]);
});
