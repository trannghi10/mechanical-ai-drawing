"""
Mechanical Kinematics & Mechanism Simulation Engine.

Simulates and analyzes positions, velocities, and trajectories of mechanical linkages:
1. Four-Bar Linkage (Cơ cấu 4 khâu bản lề):
   - Grashof condition evaluation (Crank-rocker, Double-crank, Double-rocker).
   - Solves coupler point trajectory and rocker output angle across full 360° input crank rotation.
2. Slider-Crank Mechanism (Cơ cấu tay quay - con trượt):
   - Piston displacement x(theta), velocity v(theta), and acceleration a(theta).
   - Stroke length, top dead center (TDC), and bottom dead center (BDC).
"""

import math
from typing import Dict, Any, List, Optional, Tuple


class KinematicsEngine:

    @classmethod
    def simulate_slider_crank(
        cls,
        crank_radius_r: float,
        connecting_rod_l: float,
        rpm: float = 60.0,
        steps: int = 36
    ) -> Dict[str, Any]:
        """
        Simulates slider-crank displacement, velocity, and acceleration:
        r: crank radius (mm)
        l: connecting rod length (mm)
        rpm: rotation speed (vòng/phút)
        """
        if crank_radius_r >= connecting_rod_l:
            raise ValueError("Chiều dài thanh truyền L phải lớn hơn bán kính tay quay r (L > r).")

        omega = 2.0 * math.pi * (rpm / 60.0)  # rad/s
        lam = crank_radius_r / connecting_rod_l
        stroke = 2.0 * crank_radius_r

        trajectory: List[Dict[str, float]] = []
        max_vel = 0.0
        max_acc = 0.0

        for i in range(steps + 1):
            theta_deg = (360.0 / steps) * i
            theta_rad = math.radians(theta_deg)

            # Displacement from Top Dead Center (TDC): x = r*(1 - cosθ) + (r*λ/2)*sin²θ
            disp = crank_radius_r * (1.0 - math.cos(theta_rad)) + (crank_radius_r * lam / 2.0) * (math.sin(theta_rad) ** 2)
            # Velocity: v = r*ω*(sinθ + (λ/2)*sin(2θ))
            vel = (crank_radius_r * 1e-3) * omega * (math.sin(theta_rad) + (lam / 2.0) * math.sin(2.0 * theta_rad))  # m/s
            # Acceleration: a = r*ω²*(cosθ + λ*cos(2θ))
            acc = (crank_radius_r * 1e-3) * (omega ** 2) * (math.cos(theta_rad) + lam * math.cos(2.0 * theta_rad))  # m/s²

            max_vel = max(max_vel, abs(vel))
            max_acc = max(max_acc, abs(acc))

            # Coordinates of Crank Pin (B) and Slider Pin (C)
            bx = crank_radius_r * math.cos(theta_rad)
            by = crank_radius_r * math.sin(theta_rad)
            cx = disp - crank_radius_r  # linear position along X-axis

            trajectory.append({
                "angle_deg": round(theta_deg, 1),
                "displacement_mm": round(disp, 2),
                "velocity_m_s": round(vel, 3),
                "acceleration_m_s2": round(acc, 3),
                "crank_pin": {"x": round(bx, 2), "y": round(by, 2)},
                "slider_pin": {"x": round(cx, 2), "y": 0.0}
            })

        return {
            "mechanism": "slider_crank",
            "stroke_mm": round(stroke, 2),
            "crank_radius_r_mm": crank_radius_r,
            "connecting_rod_l_mm": connecting_rod_l,
            "lambda_ratio": round(lam, 3),
            "angular_velocity_rad_s": round(omega, 3),
            "max_velocity_m_s": round(max_vel, 2),
            "max_acceleration_m_s2": round(max_acc, 2),
            "trajectory_points": trajectory,
            "summary": f"Cơ cấu tay quay - con trượt r={crank_radius_r}mm, L={connecting_rod_l}mm (Hành trình S={stroke}mm): Vận tốc cực đại {max_vel:.2f} m/s, gia tốc {max_acc:.2f} m/s² tại {rpm} RPM."
        }

    @classmethod
    def simulate_four_bar(
        cls,
        link_ground_d: float,
        link_crank_a: float,
        link_coupler_b: float,
        link_rocker_c: float,
        steps: int = 36
    ) -> Dict[str, Any]:
        """
        Simulates 4-bar linkage kinematics via Freudenstein analytical loop equations:
        a: crank (khâu chủ động)
        b: coupler (khâu truyền động)
        c: rocker (khâu bị động)
        d: ground (giá cố định)
        """
        links = [link_crank_a, link_coupler_b, link_rocker_c, link_ground_d]
        s = min(links)
        l = max(links)
        other = sum(links) - s - l

        # Grashof condition: s + l <= p + q
        is_grashof = (s + l) <= other
        mech_type = "Crank-Rocker (Tay quay - con lắc)" if is_grashof and s == link_crank_a else "Double-Rocker (Hai cần lắc)" if not is_grashof else "Grashof Linkage"

        trajectory = []
        valid_steps = 0

        for i in range(steps + 1):
            theta_deg = (360.0 / steps) * i
            theta_rad = math.radians(theta_deg)

            # Crank pin A: (a*cosθ, a*sinθ)
            ax = link_crank_a * math.cos(theta_rad)
            ay = link_crank_a * math.sin(theta_rad)

            # Distance from A to ground rocker pivot D(d, 0)
            dx_ad = link_ground_d - ax
            dy_ad = -ay
            dist_ad = math.hypot(dx_ad, dy_ad)

            # Check triangle inequality for links b, c, dist_ad
            if abs(link_coupler_b - link_rocker_c) <= dist_ad <= (link_coupler_b + link_rocker_c):
                valid_steps += 1
                # Angle of AD vector
                alpha = math.atan2(dy_ad, dx_ad)
                cos_beta = (dist_ad ** 2 + link_rocker_c ** 2 - link_coupler_b ** 2) / (2.0 * dist_ad * link_rocker_c)
                cos_beta = max(-1.0, min(1.0, cos_beta))
                beta = math.acos(cos_beta)

                # Rocker angle psi
                psi = alpha + beta
                bx = link_ground_d - link_rocker_c * math.cos(psi)
                by = link_rocker_c * math.sin(psi)

                trajectory.append({
                    "theta_deg": round(theta_deg, 1),
                    "crank_point": {"x": round(ax, 2), "y": round(ay, 2)},
                    "rocker_point": {"x": round(bx, 2), "y": round(by, 2)},
                    "rocker_angle_deg": round(math.degrees(psi), 1)
                })

        return {
            "mechanism": "four_bar_linkage",
            "type": mech_type,
            "is_grashof": is_grashof,
            "lengths": {
                "crank_a": link_crank_a,
                "coupler_b": link_coupler_b,
                "rocker_c": link_rocker_c,
                "ground_d": link_ground_d
            },
            "mobility": 1,
            "valid_range_deg": round((valid_steps / (steps + 1)) * 360.0, 1),
            "trajectory": trajectory,
            "summary": f"Cơ cấu 4 khâu bản lề ({mech_type}): Grashof={'Đạt' if is_grashof else 'Không'}, khâu a={link_crank_a}, b={link_coupler_b}, c={link_rocker_c}, d={link_ground_d} mm."
        }

