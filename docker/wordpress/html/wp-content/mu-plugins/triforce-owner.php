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
    if (!triforce_is_admin($user)) {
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

add_action('rest_api_init', function () {
    register_rest_route('triforce/v1', '/check', [
        'methods' => 'POST',
        'permission_callback' => '__return_true',
        'callback' => function (WP_REST_Request $request) {
            $ticket = $request->get_json_params()['ticket'] ?? '';
            if (is_string($ticket) && preg_match('/^[a-f0-9]{64}$/D', $ticket)) {
                $key = 'tf_admin_' . hash('sha256', $ticket);
                $uid = get_transient($key);
                if ($uid && triforce_is_admin(get_userdata($uid))) {
                    return new WP_REST_Response(['uid' => $uid], 200, ['Cache-Control' => 'no-store']);
                }
                delete_transient($key);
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
                    if (triforce_is_admin($user)) {
                        $ticket = bin2hex(random_bytes(32));
                        if (set_transient('tf_admin_' . hash('sha256', $ticket), $user->ID, 90 * DAY_IN_SECONDS)) {
                            return new WP_REST_Response(['state' => $state[0], 'email' => $user->user_email,
                                'uid' => $user->ID, 'ticket' => $ticket], 200, ['Cache-Control' => 'no-store']);
                        }
                    }
                }
            }
            return new WP_Error('invalid_proof', 'Invalid proof', ['status' => 403]);
        },
    ]);
});
