# -*- coding: utf-8 -*-

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    def _default_is_standalone_delivery(self):
        # Direct delivery orders are standalone. Deliveries created from a sales order are not.
        if (
            self.env.context.get('restricted_picking_type_code') == 'outgoing'
            and not self.env.context.get('default_sale_id')
        ):
            return True
        return False

    is_standalone_delivery = fields.Boolean(
        string='Standalone Delivery',
        default=_default_is_standalone_delivery,
        copy=False,
        tracking=True,
        index=True,
        help="Set automatically on a delivery created directly, without a sales order. "
             "Done standalone deliveries can be selected on a customer invoice.",
    )
    inv_status = fields.Selection(
        selection=[
            ('pending', 'Pending'),
            ('invoiced', 'Invoiced'),
        ],
        string='Invoice Status',
        copy=False,
        index=True,
        help="Empty unless this is a standalone delivery. "
             "Pending until the related customer invoice is confirmed.",
    )
    standalone_invoice_ids = fields.Many2many(
        comodel_name='account.move',
        relation='account_move_standalone_picking_rel',
        column1='picking_id',
        column2='move_id',
        string='Standalone Invoices',
        copy=False,
    )
    standalone_invoice_count = fields.Integer(
        string='Invoice Count',
        compute='_compute_standalone_invoice_count',
    )

    @api.depends('standalone_invoice_ids')
    def _compute_standalone_invoice_count(self):
        for picking in self:
            picking.standalone_invoice_count = len(
                picking.standalone_invoice_ids.filtered(lambda inv: inv.state != 'cancel')
            )

    @api.onchange('is_standalone_delivery', 'sale_id', 'picking_type_id')
    def _onchange_is_standalone_delivery(self):
        if self.state and self.state != 'draft':
            return
        if self.sale_id or (self.picking_type_code and self.picking_type_code != 'outgoing'):
            self.is_standalone_delivery = False
        elif self.picking_type_code == 'outgoing' and not self.sale_id and not self._origin:
            self.is_standalone_delivery = True
        if self.is_standalone_delivery:
            if self.inv_status != 'invoiced':
                self.inv_status = 'pending'
        else:
            self.inv_status = False

    @api.constrains('is_standalone_delivery', 'sale_id', 'picking_type_code', 'partner_id', 'state')
    def _check_is_standalone_delivery(self):
        for picking in self:
            if not picking.is_standalone_delivery:
                continue
            if picking.sale_id:
                raise ValidationError(_(
                    "Delivery %(delivery)s is linked to sales order %(order)s and cannot be a standalone delivery.",
                    delivery=picking.display_name,
                    order=picking.sale_id.display_name,
                ))
            if picking.picking_type_code != 'outgoing':
                raise ValidationError(_(
                    "Only delivery orders can be marked as standalone deliveries (%(delivery)s).",
                    delivery=picking.display_name,
                ))
            if picking.state == 'draft' and not picking.partner_id:
                raise ValidationError(_(
                    "Delivery Address is required on standalone delivery %(delivery)s.",
                    delivery=picking.display_name,
                ))

    def _sync_inv_status_from_invoices(self):
        """Pending until a linked invoice is posted; then Invoiced. Otherwise empty."""
        grouped = {
            'invoiced': self.env['stock.picking'],
            'pending': self.env['stock.picking'],
            False: self.env['stock.picking'],
        }
        for picking in self:
            if not picking.is_standalone_delivery:
                target = False
            elif picking.standalone_invoice_ids.filtered(lambda inv: inv.state == 'posted'):
                target = 'invoiced'
            else:
                target = 'pending'
            if picking.inv_status != target:
                grouped[target] |= picking
        for status, pickings in grouped.items():
            if pickings:
                pickings.with_context(sync_standalone_inv_status=True).sudo().write({
                    'inv_status': status,
                })

    def action_view_standalone_invoices(self):
        self.ensure_one()
        invoices = self.standalone_invoice_ids.filtered(lambda inv: inv.state != 'cancel')
        action = {
            'name': _('Invoice'),
            'type': 'ir.actions.act_window',
            'res_model': 'account.move',
            'context': {
                'create': False,
                'default_move_type': 'out_invoice',
            },
        }
        if len(invoices) == 1:
            action.update({
                'view_mode': 'form',
                'res_id': invoices.id,
                'views': [(self.env.ref('account.view_move_form').id, 'form')],
            })
        else:
            action.update({
                'view_mode': 'list,form',
                'domain': [('id', 'in', invoices.ids)],
            })
        return action

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.context.get('sync_standalone_inv_status'):
            cleaned = []
            for vals in vals_list:
                vals = dict(vals)
                vals.pop('inv_status', None)
                vals['inv_status'] = 'pending' if vals.get('is_standalone_delivery') else False
                cleaned.append(vals)
            vals_list = cleaned
        return super().create(vals_list)

    def write(self, vals):
        vals = dict(vals)
        syncing = self.env.context.get('sync_standalone_inv_status')
        if 'inv_status' in vals and not syncing:
            vals.pop('inv_status')
            if not vals:
                return True
        if not syncing and 'is_standalone_delivery' in vals:
            new_value = bool(vals['is_standalone_delivery'])
            changing = self.filtered(lambda picking: bool(picking.is_standalone_delivery) != new_value)
            not_draft = changing.filtered(lambda picking: picking.state != 'draft')
            if not_draft:
                raise UserError(_(
                    "Standalone Delivery can only be changed while the delivery is in draft."
                ))
            if not new_value:
                linked = changing.filtered(
                    lambda picking: picking.standalone_invoice_ids.filtered(lambda inv: inv.state != 'cancel')
                )
                if linked:
                    raise UserError(_(
                        "Remove %(deliveries)s from the invoice before turning off Standalone Delivery.",
                        deliveries=", ".join(linked.mapped('display_name')),
                    ))
        res = super().write(vals)
        if not syncing and 'is_standalone_delivery' in vals:
            self._sync_inv_status_from_invoices()
        return res

    def action_cancel(self):
        invoiced = self.filtered(
            lambda picking: picking.standalone_invoice_ids.filtered(lambda inv: inv.state != 'cancel')
        )
        if invoiced:
            raise UserError(_(
                "Remove %(deliveries)s from the invoice before cancelling.",
                deliveries=", ".join(invoiced.mapped('display_name')),
            ))
        return super().action_cancel()
