# -*- coding: utf-8 -*-

from collections import defaultdict

from odoo import _, api, fields, models, Command
from odoo.exceptions import UserError, ValidationError
from odoo.tools import float_is_zero


class AccountMove(models.Model):
    _inherit = 'account.move'

    standalone_picking_ids = fields.Many2many(
        comodel_name='stock.picking',
        relation='account_move_standalone_picking_rel',
        column1='move_id',
        column2='picking_id',
        string='Deliveries',
        copy=False,
        domain="""[
            '|',
                ('id', 'in', standalone_picking_ids),
                '&', '&', '&', '&', '&', '&', '&',
                    ('is_standalone_delivery', '=', True),
                    ('state', '=', 'done'),
                    ('picking_type_code', '=', 'outgoing'),
                    ('inv_status', '=', 'pending'),
                    ('standalone_invoice_ids', '=', False),
                    ('partner_id', '!=', False),
                    ('partner_id.commercial_partner_id', '=', commercial_partner_id),
                    '|',
                        ('company_id', '=', False),
                        ('company_id', '=', company_id)
        ]""",
        help="Done standalone deliveries for this customer that are not yet linked "
             "to another invoice. Invoice lines are filled from the selected deliveries.",
    )
    standalone_delivery_count = fields.Integer(
        string='Delivery Count',
        compute='_compute_standalone_delivery_count',
    )
    has_manual_invoice_lines = fields.Boolean(
        string='Has Manual Invoice Lines',
        compute='_compute_has_manual_invoice_lines',
        help="True when product lines were added manually (no deliveries selected). "
             "In that case the Deliveries field is locked.",
    )

    @api.depends('standalone_picking_ids')
    def _compute_standalone_delivery_count(self):
        for move in self:
            move.standalone_delivery_count = len(move.standalone_picking_ids)

    @api.depends(
        'standalone_picking_ids',
        'invoice_line_ids',
        'invoice_line_ids.product_id',
        'invoice_line_ids.display_type',
    )
    def _compute_has_manual_invoice_lines(self):
        for move in self:
            if move.standalone_picking_ids:
                move.has_manual_invoice_lines = False
            else:
                move.has_manual_invoice_lines = bool(move.invoice_line_ids.filtered(
                    lambda line: line.display_type == 'product' and line.product_id
                ))

    @api.onchange('partner_id', 'move_type', 'invoice_line_ids')
    def _onchange_standalone_pickings(self):
        pickings = self.standalone_picking_ids
        if not pickings:
            return
        if (
            self.move_type != 'out_invoice'
            or not self.partner_id
            or self.invoice_line_ids.sale_line_ids
        ):
            self.standalone_picking_ids = [Command.clear()]
            return
        commercial = self.partner_id.commercial_partner_id
        kept = pickings.filtered(
            lambda picking: picking.partner_id.commercial_partner_id == commercial
        )
        if kept != pickings:
            self.standalone_picking_ids = kept

    def _standalone_picking_error(self, picking):
        self.ensure_one()
        if picking.picking_type_code != 'outgoing' or picking.sale_id or not picking.is_standalone_delivery:
            return _(
                "%(delivery)s is not a standalone delivery order.",
                delivery=picking.display_name,
            )
        if picking.state != 'done':
            return _(
                "%(delivery)s must be done before it can be added to an invoice.",
                delivery=picking.display_name,
            )
        if (
            not self.partner_id
            or not picking.partner_id
            or picking.partner_id.commercial_partner_id != self.commercial_partner_id
        ):
            return _(
                "%(delivery)s does not belong to this customer.",
                delivery=picking.display_name,
            )
        if picking.company_id and self.company_id and picking.company_id != self.company_id:
            return _(
                "%(delivery)s belongs to another company.",
                delivery=picking.display_name,
            )
        other_invoices = picking.standalone_invoice_ids.filtered(
            lambda invoice: invoice != self and invoice.state != 'cancel'
        )
        if other_invoices:
            return _(
                "%(delivery)s is already selected on another invoice.",
                delivery=picking.display_name,
            )
        return False

    @api.constrains(
        'standalone_picking_ids', 'partner_id', 'move_type', 'company_id', 'state', 'line_ids',
    )
    def _check_standalone_pickings(self):
        for move in self:
            pickings = move.standalone_picking_ids
            if not pickings:
                continue
            if move.state == 'cancel':
                raise ValidationError(_("Deliveries cannot be kept on a cancelled invoice."))
            if move.move_type != 'out_invoice':
                raise ValidationError(_("Deliveries can only be set on customer invoices."))
            if move.line_ids.sale_line_ids:
                raise ValidationError(_(
                    "Deliveries can only be set on invoices that are not linked to a sales order."
                ))
            if not move.partner_id:
                raise ValidationError(_("Select a customer before choosing deliveries."))
            # Deliveries cannot be mixed with manually added product lines.
            # (When lines come from deliveries, standalone_picking_ids is set first / together.)
            errors = [error for error in (move._standalone_picking_error(picking) for picking in pickings) if error]
            if errors:
                raise ValidationError("\n".join(errors))

    def _get_standalone_delivery_product_quantities(self):
        """Aggregate delivered quantities per product from stock.move.quantity."""
        self.ensure_one()
        qty_by_product = defaultdict(float)
        for picking in self.standalone_picking_ids:
            moves = picking.move_ids.filtered(
                lambda move: move.state == 'done' and move.product_id and not move.product_uom.is_zero(move.quantity)
            )
            for stock_move in moves:
                product = stock_move.product_id
                qty = stock_move.product_uom._compute_quantity(
                    stock_move.quantity,
                    product.uom_id,
                    rounding_method='HALF-UP',
                )
                qty_by_product[product] += qty
        return qty_by_product

    def _get_preserved_delivery_line_values(self):
        """Keep user-set unit price and taxes per product across line rebuilds."""
        self.ensure_one()
        preserved = {}
        for line in self.invoice_line_ids.filtered(
            lambda l: l.display_type == 'product' and l.product_id
        ):
            # First line for a product wins (duplicates are discarded on rebuild).
            preserved.setdefault(line.product_id.id, {
                'price_unit': line.price_unit,
                'tax_ids': line.tax_ids.ids,
            })
        return preserved

    def _prepare_standalone_delivery_invoice_line_commands(self):
        """Rebuild product lines from deliveries only (no empty/duplicate leftovers).

        All product lines are removed first — including empty editable-list rows —
        then one line per product is created from stock.move quantities. Previously
        set Unit Price / Taxes are re-applied on matching products.
        """
        self.ensure_one()
        preserved = self._get_preserved_delivery_line_values()

        # Drop every product row (real lines + empty "Add a line" ghosts).
        commands = [
            Command.delete(line.id)
            for line in self.invoice_line_ids.filtered(lambda l: l.display_type == 'product')
        ]
        if not self.standalone_picking_ids:
            return commands

        for product, quantity in self._get_standalone_delivery_product_quantities().items():
            if product.uom_id.is_zero(quantity):
                continue
            vals = {
                'display_type': 'product',
                'product_id': product.id,
                'product_uom_id': product.uom_id.id,
                'quantity': quantity,
            }
            if product.id in preserved:
                vals['price_unit'] = preserved[product.id]['price_unit']
                vals['tax_ids'] = [Command.set(preserved[product.id]['tax_ids'])]
            commands.append(Command.create(vals))
        return commands

    def _apply_preserved_delivery_line_prices(self, preserved):
        """Re-apply price/taxes after create (product compute can reset price_unit)."""
        if not preserved:
            return
        for line in self.invoice_line_ids.filtered(
            lambda l: l.display_type == 'product' and l.product_id.id in preserved
        ):
            values = preserved[line.product_id.id]
            line.with_context(sync_standalone_delivery_lines=True).write({
                'price_unit': values['price_unit'],
                'tax_ids': [Command.set(values['tax_ids'])],
            })

    def _sync_invoice_lines_from_standalone_pickings(self):
        moves = self.filtered(
            lambda m: m.move_type == 'out_invoice'
            and m.state == 'draft'
            and not m.line_ids.sale_line_ids
        )
        for move in moves:
            preserved = move._get_preserved_delivery_line_values()
            move.with_context(sync_standalone_delivery_lines=True).write({
                'invoice_line_ids': move._prepare_standalone_delivery_invoice_line_commands(),
            })
            move._apply_preserved_delivery_line_prices(preserved)

    @api.onchange('standalone_picking_ids')
    def _onchange_standalone_picking_ids_lines(self):
        if self.move_type != 'out_invoice' or self.invoice_line_ids.sale_line_ids:
            return
        preserved = self._get_preserved_delivery_line_values()
        self.invoice_line_ids = self._prepare_standalone_delivery_invoice_line_commands()
        # Onchange: set price/taxes on virtual lines after rebuild.
        for line in self.invoice_line_ids.filtered(
            lambda l: l.display_type == 'product' and l.product_id.id in preserved
        ):
            values = preserved[line.product_id.id]
            line.price_unit = values['price_unit']
            line.tax_ids = [Command.set(values['tax_ids'])]

    def _sync_standalone_picking_status(self, previous_pickings):
        current = self.standalone_picking_ids
        (previous_pickings | current)._sync_inv_status_from_invoices()

    def action_view_standalone_deliveries(self):
        self.ensure_one()
        return {
            'name': _('Deliveries'),
            'type': 'ir.actions.act_window',
            'res_model': 'stock.picking',
            'view_mode': 'list,form',
            'domain': [('id', 'in', self.standalone_picking_ids.ids)],
            'context': {
                'create': False,
                'edit': False,
                'delete': False,
            },
        }

    @api.model_create_multi
    def create(self, vals_list):
        moves = super().create(vals_list)
        to_sync = moves.filtered('standalone_picking_ids')
        if to_sync:
            to_sync._sync_invoice_lines_from_standalone_pickings()
            to_sync.standalone_picking_ids._sync_inv_status_from_invoices()
        return moves

    def write(self, vals):
        previous = (
            self.standalone_picking_ids
            if 'standalone_picking_ids' in vals
            else self.env['stock.picking']
        )
        if 'standalone_picking_ids' in vals and not self.env.context.get('sync_standalone_delivery_lines'):
            for move in self:
                if move.standalone_picking_ids:
                    continue
                manual_lines = move.invoice_line_ids.filtered(
                    lambda line: line.display_type == 'product' and line.product_id
                )
                if manual_lines:
                    raise ValidationError(_(
                        "Deliveries cannot be selected because this invoice already has "
                        "manually added product lines. Remove those lines first."
                    ))
        res = super().write(vals)
        if 'standalone_picking_ids' in vals:
            self._sync_standalone_picking_status(previous)
            if not self.env.context.get('sync_standalone_delivery_lines'):
                self._sync_invoice_lines_from_standalone_pickings()
        return res

    def unlink(self):
        pickings = self.standalone_picking_ids
        res = super().unlink()
        if pickings:
            pickings._sync_inv_status_from_invoices()
        return res

    def button_cancel(self):
        moves = self.filtered('standalone_picking_ids')
        pickings = moves.standalone_picking_ids
        if moves:
            moves.write({'standalone_picking_ids': [Command.clear()]})
        res = super().button_cancel()
        if pickings:
            pickings._sync_inv_status_from_invoices()
        return res

    def button_draft(self):
        pickings = self.standalone_picking_ids
        res = super().button_draft()
        if pickings:
            pickings._sync_inv_status_from_invoices()
        return res

    def _check_standalone_delivery_zero_prices(self):
        """Block confirm when a delivery-linked invoice has a product with zero unit price."""
        for move in self.filtered(
            lambda m: m.standalone_picking_ids and m.is_invoice(include_receipts=True)
        ):
            zero_price_lines = move.invoice_line_ids.filtered(
                lambda line: line.display_type == 'product'
                and line.product_id
                and float_is_zero(line.price_unit, precision_rounding=line.currency_id.rounding)
            )
            if zero_price_lines:
                products = ", ".join(zero_price_lines.mapped('product_id.display_name'))
                raise UserError(_(
                    "You cannot confirm invoice %(invoice)s because the following product(s) "
                    "have a Unit Price of 0 linked to deliveries:\n%(products)s\n\n"
                    "Please set a Unit Price before confirming.",
                    invoice=move.display_name,
                    products=products,
                ))

    def _post(self, soft=True):
        self._check_standalone_delivery_zero_prices()
        posted = super()._post(soft=soft)
        pickings = posted.standalone_picking_ids
        if pickings:
            pickings._sync_inv_status_from_invoices()
        return posted
